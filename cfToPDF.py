import argparse
import html
import json
import re
import sys
import threading
import tkinter as tk
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

try:
    import cloudscraper
except ImportError:
    cloudscraper = None

from playwright.sync_api import sync_playwright


BASE_URL = "https://codeforces.com"
API_PROBLEMSET_URL = f"{BASE_URL}/api/problemset.problems"
API_USER_STATUS_URL = f"{BASE_URL}/api/user.status"
CONFIG_FILE = Path.home() / ".codeforces_to_pdf_config.json"
PAGE_SIZE = 100

THEMES = {
    "light": {
        "bg": "#f1f5f9",
        "surface": "#ffffff",
        "surface_alt": "#f8fafc",
        "border": "#cbd5e1",
        "navbar": "#0f172a",
        "navbar_btn": "#1e293b",
        "navbar_btn_hover": "#334155",
        "text": "#0f172a",
        "text_secondary": "#475569",
        "text_muted": "#64748b",
        "entry_bg": "#ffffff",
        "entry_fg": "#0f172a",
        "tree_bg": "#ffffff",
        "tree_odd": "#f8fafc",
        "tree_header_bg": "#e2e8f0",
        "tree_header_fg": "#0f172a",
        "tree_sel_bg": "#dbeafe",
        "tree_sel_fg": "#1e3a8a",
        "accent_blue": "#2563eb",
        "accent_blue_hover": "#1d4ed8",
        "accent_green": "#16a34a",
        "accent_green_hover": "#15803d",
        "accent_amber": "#f59e0b",
        "accent_amber_hover": "#d97706",
        "success_fg": "#15803d",
        "warn_fg": "#b45309",
        "error_fg": "#b91c1c",
        "theme_btn_text": "🌙 Dark Mode",
    },
    "dark": {
        "bg": "#0b1120",
        "surface": "#111827",
        "surface_alt": "#1e293b",
        "border": "#334155",
        "navbar": "#020617",
        "navbar_btn": "#1e293b",
        "navbar_btn_hover": "#334155",
        "text": "#f8fafc",
        "text_secondary": "#cbd5e1",
        "text_muted": "#94a3b8",
        "entry_bg": "#1e293b",
        "entry_fg": "#f8fafc",
        "tree_bg": "#111827",
        "tree_odd": "#162032",
        "tree_header_bg": "#1e293b",
        "tree_header_fg": "#f1f5f9",
        "tree_sel_bg": "#1d4ed8",
        "tree_sel_fg": "#ffffff",
        "accent_blue": "#3b82f6",
        "accent_blue_hover": "#2563eb",
        "accent_green": "#22c55e",
        "accent_green_hover": "#16a34a",
        "accent_amber": "#f59e0b",
        "accent_amber_hover": "#d97706",
        "success_fg": "#4ade80",
        "warn_fg": "#fbbf24",
        "error_fg": "#f87171",
        "theme_btn_text": "☀️ Light Mode",
    },
}


@dataclass
class ProblemItem:
    raw_input: str
    url: str
    default_filename: str
    title: str = "Waiting..."
    statement_html: str | None = None
    status: str = "Ready to fetch"


@dataclass
class ProblemsetEntry:
    contest_id: int
    index: str
    code: str
    name: str
    rating: int | None
    solved_count: int
    tags: list[str]

    @property
    def url(self) -> str:
        return f"{BASE_URL}/problemset/problem/{self.contest_id}/{self.index}"

    @property
    def default_filename(self) -> str:
        return f"CF_{self.contest_id}{self.index}.pdf"


def load_config() -> dict:
    if CONFIG_FILE.exists():
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_config(data: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as exc:
        print(f"[Warning] Failed to save config: {exc}", file=sys.stderr)


def fetch_problemset_from_api() -> tuple[list[ProblemsetEntry], list[str]]:
    resp = requests.get(API_PROBLEMSET_URL, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            data.get("comment", "Failed to fetch problemset from Codeforces API."))

    result = data["result"]
    problems = result.get("problems", [])
    stats = result.get("problemStatistics", [])

    solved_map: dict[tuple[int, str], int] = {}
    for st in stats:
        cid = st.get("contestId")
        idx = st.get("index")
        if cid is not None and idx is not None:
            solved_map[(int(cid), str(idx))] = int(st.get("solvedCount", 0))

    entries: list[ProblemsetEntry] = []
    tag_set: set[str] = set()

    for prob in problems:
        cid = prob.get("contestId")
        idx = prob.get("index")
        if cid is None or idx is None:
            continue
        cid_int = int(cid)
        idx_str = str(idx)
        tags = list(prob.get("tags", []))
        tag_set.update(tags)

        entries.append(
            ProblemsetEntry(
                contest_id=cid_int,
                index=idx_str,
                code=f"{cid_int}{idx_str}",
                name=str(prob.get("name", "")),
                rating=int(
                    prob["rating"]) if "rating" in prob and prob["rating"] is not None else None,
                solved_count=solved_map.get((cid_int, idx_str), 0),
                tags=tags,
            )
        )

    return entries, sorted(tag_set)


def fetch_user_solved_problems(handle: str) -> set[tuple[int, str]]:
    clean_handle = handle.strip()
    if not clean_handle:
        return set()

    resp = requests.get(API_USER_STATUS_URL, params={
                        "handle": clean_handle}, timeout=30)
    data = resp.json()
    if data.get("status") != "OK":
        raise RuntimeError(
            data.get("comment", f"Account '{clean_handle}' was not found on Codeforces."))

    solved: set[tuple[int, str]] = set()
    for sub in data.get("result", []):
        if sub.get("verdict") == "OK":
            prob = sub.get("problem", {})
            cid = prob.get("contestId")
            idx = prob.get("index")
            if cid is not None and idx is not None:
                solved.add((int(cid), str(idx)))

    return solved


def parse_problem_input(user_input: str) -> tuple[str, str]:
    raw = user_input.strip()
    if not raw:
        raise ValueError("Problem input cannot be empty.")

    if raw.startswith("http://") or raw.startswith("https://"):
        url_match = re.search(
            r"codeforces\.com/(?:(contest|gym)/(\d+)/problem/([A-Za-z0-9]+)|problemset/problem/(\d+)/([A-Za-z0-9]+))",
            raw,
            re.IGNORECASE,
        )
        if not url_match:
            raise ValueError(f"Unrecognized Codeforces URL format: {raw}")

        if url_match.group(1):
            kind, cid, idx = url_match.group(1).lower(
            ), url_match.group(2), url_match.group(3).upper()
            clean_url = f"{BASE_URL}/{kind}/{cid}/problem/{idx}"
            return clean_url, f"CF_{cid}{idx}.pdf"
        else:
            cid, idx = url_match.group(4), url_match.group(5).upper()
            clean_url = f"{BASE_URL}/problemset/problem/{cid}/{idx}"
            return clean_url, f"CF_{cid}{idx}.pdf"

    id_match = re.fullmatch(r"(\d+)\s*/?\s*([A-Za-z][A-Za-z0-9]*)", raw)
    if id_match:
        cid, idx = id_match.group(1), id_match.group(2).upper()
        if int(cid) >= 100000:
            url = f"{BASE_URL}/gym/{cid}/problem/{idx}"
        else:
            url = f"{BASE_URL}/problemset/problem/{cid}/{idx}"
        return url, f"CF_{cid}{idx}.pdf"

    raise ValueError(
        f"Invalid input '{raw}'. Enter a Codeforces URL or problem ID such as '1A' or '1900B1'."
    )


def fetch_html_fast(url: str) -> str | None:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }

    try:
        if cloudscraper is not None:
            scraper = cloudscraper.create_scraper()
            resp = scraper.get(url, headers=headers, timeout=20)
        else:
            resp = requests.get(url, headers=headers, timeout=20)

        if resp.status_code == 200 and "problem-statement" in resp.text:
            return resp.text
    except requests.RequestException:
        pass

    return None


def fetch_html_browser(url: str) -> str:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_selector("div.problem-statement", timeout=30000)
        content = page.content()
        browser.close()
        return content


def fetch_problem_page(url: str) -> str:
    raw_html = fetch_html_fast(url)
    if raw_html is None:
        raw_html = fetch_html_browser(url)
    return raw_html


def convert_cf_math(text_html: str) -> str:
    text_html = re.sub(r"\$\$\$\$\$\$(.+?)\$\$\$\$\$\$",
                       r"$$\1$$", text_html, flags=re.DOTALL)
    text_html = re.sub(r"\$\$\$(.+?)\$\$\$", r"$\1$",
                       text_html, flags=re.DOTALL)
    return text_html


def extract_problem_statement(page_html: str) -> tuple[str, str]:
    soup = BeautifulSoup(page_html, "html.parser")
    statement = soup.select_one("div.problem-statement")
    if statement is None:
        raise RuntimeError(
            "Problem element (.problem-statement) was not found. "
            "Make sure the problem ID/URL is valid and accessible."
        )

    for img in statement.find_all("img"):
        src = img.get("src")
        if src:
            img["src"] = urljoin(BASE_URL, src)

    for copy_btn in statement.select(".input-output-copier"):
        copy_btn.decompose()

    for pre in statement.select(".sample-test pre"):
        lines = pre.select("div.test-example-line")
        if lines:
            clean_text = "\n".join(line.get_text() for line in lines)
            pre.clear()
            pre.string = clean_text
        else:
            for br in pre.find_all("br"):
                br.replace_with("\n")

    title_el = statement.select_one(".header .title")
    title = title_el.get_text(strip=True) if title_el else "Codeforces Problem"
    statement_html = convert_cf_math(str(statement))
    return title, statement_html


def build_printable_html(problems: list[tuple[str, str, str]], doc_title: str = "Codeforces Problems") -> str:
    sections = []
    for idx, (_title, statement_html, source_url) in enumerate(problems):
        escaped_url = html.escape(source_url)
        page_break_cls = "problem-section with-break" if idx < len(
            problems) - 1 else "problem-section"
        sections.append(
            f"""
            <section class="{page_break_cls}">
              <div class="source-banner">
                Codeforces Problem &bull; <a href="{escaped_url}">{escaped_url}</a>
              </div>
              {statement_html}
            </section>
            """
        )

    body_content = "\n".join(sections)
    escaped_doc_title = html.escape(doc_title)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>{escaped_doc_title}</title>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" />
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
  <script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
    onload="renderMathInElement(document.body, {{
      delimiters: [
        {{left: '$$', right: '$$', display: true}},
        {{left: '$', right: '$', display: false}}
      ],
      throwOnError: false
    }});"></script>
  <style>
    @page {{
      size: A4;
      margin: 18mm 16mm;
    }}
    body {{
      font-family: 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
      font-size: 11pt;
      line-height: 1.55;
      color: #1f2328;
      margin: 0;
      padding: 0;
    }}
    .problem-section.with-break {{
      page-break-after: always;
      break-after: page;
    }}
    .source-banner {{
      font-size: 8.5pt;
      color: #59636e;
      border-bottom: 1px solid #d0d7de;
      padding-bottom: 6px;
      margin-bottom: 14px;
    }}
    .source-banner a {{
      color: #0969da;
      text-decoration: none;
    }}
    .problem-statement .header {{
      text-align: center;
      margin-bottom: 18px;
    }}
    .problem-statement .header .title {{
      font-size: 18pt;
      font-weight: 700;
      margin-bottom: 6px;
      color: #111827;
    }}
    .problem-statement .header .time-limit,
    .problem-statement .header .memory-limit,
    .problem-statement .header .input-file,
    .problem-statement .header .output-file {{
      font-size: 9.5pt;
      color: #4b5563;
      line-height: 1.4;
    }}
    .problem-statement .header .property-title {{
      display: inline;
      font-weight: 600;
    }}
    .problem-statement .header .property-title::after {{
      content: ": ";
    }}
    .problem-statement .section-title {{
      font-size: 12.5pt;
      font-weight: 700;
      margin-top: 16px;
      margin-bottom: 6px;
      color: #111827;
    }}
    .problem-statement p {{
      margin: 0 0 10px 0;
    }}
    .problem-statement ul, .problem-statement ol {{
      margin: 6px 0 10px 22px;
      padding: 0;
    }}
    .problem-statement img {{
      max-width: 100%;
      height: auto;
      display: block;
      margin: 10px auto;
    }}
    .problem-statement .tex-font-style-tt,
    .problem-statement code,
    .problem-statement tt {{
      font-family: 'Consolas', 'Courier New', monospace;
      font-size: 10pt;
      background: #f3f4f6;
      padding: 1px 4px;
      border-radius: 3px;
    }}
    .problem-statement .sample-tests {{
      margin-top: 14px;
    }}
    .problem-statement .sample-test {{
      border: 1px solid #d0d7de;
      border-radius: 6px;
      overflow: hidden;
      margin-top: 8px;
    }}
    .problem-statement .sample-test .input,
    .problem-statement .sample-test .output {{
      border-bottom: 1px solid #d0d7de;
      page-break-inside: avoid;
    }}
    .problem-statement .sample-test .output:last-child {{
      border-bottom: none;
    }}
    .problem-statement .sample-test .title {{
      background-color: #f6f8fa;
      font-weight: 700;
      font-size: 9.5pt;
      padding: 5px 10px;
      border-bottom: 1px solid #d0d7de;
      text-align: left;
    }}
    .problem-statement .sample-test pre {{
      margin: 0;
      padding: 8px 10px;
      font-family: 'Consolas', 'Courier New', monospace;
      font-size: 9.5pt;
      line-height: 1.4;
      white-space: pre-wrap;
      word-break: break-word;
      background-color: #ffffff;
    }}
    .problem-statement .note {{
      margin-top: 14px;
      padding: 10px 12px;
      background: #f8fafc;
      border-left: 3px solid #0969da;
      border-radius: 3px;
    }}
    .problem-statement .note .section-title {{
      margin-top: 0;
    }}
  </style>
</head>
<body>
  {body_content}
</body>
</html>
"""


def render_html_to_pdf(full_html: str, output_pdf: Path) -> None:
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(full_html, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(600)
        page.pdf(
            path=str(output_pdf),
            format="A4",
            print_background=True,
            margin={"top": "15mm", "bottom": "15mm",
                    "left": "14mm", "right": "14mm"},
        )
        browser.close()


def convert_problem_to_pdf(problem_input: str, output_path: str | None = None) -> Path:
    url, default_filename = parse_problem_input(problem_input)
    out_file = Path(output_path) if output_path else Path(default_filename)

    print(f"[1/3] Fetching problem from: {url}")
    raw_html = fetch_problem_page(url)

    print("[2/3] Extracting and formatting problem statement...")
    title, statement_html = extract_problem_statement(raw_html)
    printable_html = build_printable_html(
        [(title, statement_html, url)], doc_title=title)

    print(f"[3/3] Generating PDF '{out_file}' for '{title}'...")
    render_html_to_pdf(printable_html, out_file)

    print(f"Done! PDF saved to: {out_file.resolve()}")
    return out_file


def bind_hover(widget: tk.Button, normal_bg: str, hover_bg: str) -> None:
    def on_enter(_e: tk.Event) -> None:
        if str(widget["state"]) != "disabled":
            widget.config(bg=hover_bg)

    def on_leave(_e: tk.Event) -> None:
        widget.config(bg=normal_bg)

    widget.bind("<Enter>", on_enter)
    widget.bind("<Leave>", on_leave)


class CartWindow(tk.Toplevel):
    def __init__(self, app: "CodeforcesCartApp"):
        super().__init__(app.root)
        self.app = app
        self.title("Problem Cart - Codeforces to PDF")
        self.geometry("780x560")
        self.minsize(650, 480)
        self.transient(app.root)

        self.mode_var = tk.StringVar(value="merged")
        self.output_dir_var = tk.StringVar(
            value=str(Path.cwd() / "output_pdf"))
        self.merged_file_var = tk.StringVar(
            value=str(Path.cwd() / "Codeforces_Bundle.pdf"))
        self.is_converting = False

        self._build_ui()
        self.apply_theme()
        self.refresh_cart_list()

    def _build_ui(self) -> None:
        self.header = tk.Frame(self, padx=20, pady=14)
        self.header.pack(fill="x")

        self.header_title = tk.Label(
            self.header,
            text="🛒 Your Problem Cart",
            font=("Segoe UI", 14, "bold"),
        )
        self.header_title.pack(side="left")

        self.count_label = tk.Label(
            self.header,
            text="0 problems",
            font=("Segoe UI", 10, "bold"),
            padx=10,
            pady=3,
        )
        self.count_label.pack(side="right")

        self.list_frame = tk.Frame(self, padx=18, pady=12)
        self.list_frame.pack(fill="both", expand=True)

        columns = ("id", "title", "status", "url")
        self.tree = ttk.Treeview(
            self.list_frame, columns=columns, show="headings", selectmode="browse")
        self.tree.heading("id", text="Default File")
        self.tree.heading("title", text="Problem Title")
        self.tree.heading("status", text="Status")
        self.tree.heading("url", text="Codeforces URL")

        self.tree.column("id", width=115, anchor="w")
        self.tree.column("title", width=240, anchor="w")
        self.tree.column("status", width=120, anchor="center")
        self.tree.column("url", width=240, anchor="w")

        scrollbar = ttk.Scrollbar(
            self.list_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.item_actions = tk.Frame(self, padx=18)
        self.item_actions.pack(fill="x")

        ttk.Button(self.item_actions, text="Remove Selected",
                   command=self._remove_selected).pack(side="left")
        ttk.Button(self.item_actions, text="Clear Cart", command=self._clear_cart).pack(
            side="left", padx=(8, 0)
        )

        self.options_card = tk.Frame(
            self, padx=16, pady=12, highlightthickness=1)
        self.options_card.pack(fill="x", padx=18, pady=12)

        self.options_title = tk.Label(
            self.options_card,
            text="PDF Output Settings",
            font=("Segoe UI", 10, "bold"),
        )
        self.options_title.pack(anchor="w", pady=(0, 8))

        self.radio_row = tk.Frame(self.options_card)
        self.radio_row.pack(fill="x", pady=(0, 10))

        ttk.Radiobutton(
            self.radio_row,
            text="Merge all problems into 1 PDF",
            variable=self.mode_var,
            value="merged",
            command=self._toggle_output_picker,
        ).pack(side="left", padx=(0, 20))

        ttk.Radiobutton(
            self.radio_row,
            text="Split into 1 PDF per problem",
            variable=self.mode_var,
            value="split",
            command=self._toggle_output_picker,
        ).pack(side="left")

        self.path_row = tk.Frame(self.options_card)
        self.path_row.pack(fill="x")

        self.path_label = tk.Label(
            self.path_row, text="Output PDF File:", font=("Segoe UI", 9))
        self.path_label.pack(side="left")

        self.path_entry = ttk.Entry(
            self.path_row, textvariable=self.merged_file_var)
        self.path_entry.pack(side="left", fill="x", expand=True, padx=8)

        ttk.Button(self.path_row, text="Browse...",
                   command=self._browse_output).pack(side="right")

        self.footer = tk.Frame(self, padx=18, pady=12)
        self.footer.pack(fill="x")

        self.progress = ttk.Progressbar(self.footer, mode="determinate")
        self.progress.pack(fill="x", pady=(0, 10))

        self.bottom_row = tk.Frame(self.footer)
        self.bottom_row.pack(fill="x")

        self.status_label = tk.Label(
            self.bottom_row,
            text="Ready to convert problems in your cart.",
            font=("Segoe UI", 9),
        )
        self.status_label.pack(side="left")

        self.convert_btn = tk.Button(
            self.bottom_row,
            text="Convert to PDF Now",
            font=("Segoe UI", 10, "bold"),
            fg="#ffffff",
            activeforeground="#ffffff",
            relief="flat",
            padx=18,
            pady=8,
            cursor="hand2",
            command=self._start_conversion,
        )
        self.convert_btn.pack(side="right")

    def apply_theme(self) -> None:
        t = THEMES[self.app.theme_name]
        self.configure(bg=t["bg"])
        self.header.configure(bg=t["navbar"])
        self.header_title.configure(bg=t["navbar"], fg="#ffffff")
        self.count_label.configure(bg=t["navbar_btn"], fg="#93c5fd")

        self.list_frame.configure(bg=t["bg"])
        self.item_actions.configure(bg=t["bg"])
        self.options_card.configure(
            bg=t["surface"], highlightbackground=t["border"])
        self.options_title.configure(bg=t["surface"], fg=t["text"])
        self.radio_row.configure(bg=t["surface"])
        self.path_row.configure(bg=t["surface"])
        self.path_label.configure(bg=t["surface"], fg=t["text_secondary"])

        self.footer.configure(bg=t["bg"])
        self.bottom_row.configure(bg=t["bg"])
        self.status_label.configure(bg=t["bg"], fg=t["text_secondary"])

        self.convert_btn.configure(
            bg=t["accent_blue"], activebackground=t["accent_blue_hover"])
        bind_hover(self.convert_btn, t["accent_blue"], t["accent_blue_hover"])

        self.tree.tag_configure(
            "even", background=t["tree_bg"], foreground=t["text"])
        self.tree.tag_configure(
            "odd", background=t["tree_odd"], foreground=t["text"])

    def _toggle_output_picker(self) -> None:
        if self.mode_var.get() == "merged":
            self.path_label.config(text="Output PDF File:")
            self.path_entry.config(textvariable=self.merged_file_var)
        else:
            self.path_label.config(text="Output Folder:")
            self.path_entry.config(textvariable=self.output_dir_var)

    def _browse_output(self) -> None:
        if self.mode_var.get() == "merged":
            chosen = filedialog.asksaveasfilename(
                parent=self,
                title="Save Merged PDF",
                defaultextension=".pdf",
                filetypes=[("PDF Files", "*.pdf")],
                initialfile=Path(self.merged_file_var.get()).name,
            )
            if chosen:
                self.merged_file_var.set(chosen)
        else:
            chosen = filedialog.askdirectory(
                parent=self, title="Select Output PDF Folder")
            if chosen:
                self.output_dir_var.set(chosen)

    def refresh_cart_list(self) -> None:
        for row in self.tree.get_children():
            self.tree.delete(row)

        for idx, item in enumerate(self.app.cart):
            tag = "even" if idx % 2 == 0 else "odd"
            self.tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(item.default_filename, item.title,
                        item.status, item.url),
                tags=(tag,),
            )
        label = "problem" if len(self.app.cart) == 1 else "problems"
        self.count_label.config(text=f"{len(self.app.cart)} {label}")

    def _remove_selected(self) -> None:
        if self.is_converting:
            return
        selected = self.tree.selection()
        if not selected:
            return
        idx = int(selected[0])
        self.app.remove_from_cart(idx)
        self.refresh_cart_list()

    def _clear_cart(self) -> None:
        if self.is_converting or not self.app.cart:
            return
        if messagebox.askyesno("Confirm", "Remove all problems from your cart?", parent=self):
            self.app.clear_cart()
            self.refresh_cart_list()

    def _start_conversion(self) -> None:
        if self.is_converting:
            return
        if not self.app.cart:
            messagebox.showwarning(
                "Empty Cart", "Please add at least 1 problem first.", parent=self)
            return

        mode = self.mode_var.get()
        target = self.merged_file_var.get().strip(
        ) if mode == "merged" else self.output_dir_var.get().strip()
        if not target:
            messagebox.showwarning(
                "Missing Output", "Please specify an output path first.", parent=self)
            return

        self.is_converting = True
        self.convert_btn.config(state="disabled", text="Processing...")
        self.progress["maximum"] = len(self.app.cart) + 1
        self.progress["value"] = 0

        threading.Thread(
            target=self._run_conversion_worker,
            args=(mode, target),
            daemon=True,
        ).start()

    def _run_conversion_worker(self, mode: str, target: str) -> None:
        try:
            items = list(self.app.cart)
            extracted: list[tuple[ProblemItem, str, str]] = []

            for i, item in enumerate(items, start=1):
                self._ui_update(
                    f"Fetching problem {i}/{len(items)}: {item.raw_input}...", i - 0.5)
                if item.statement_html is None:
                    raw_html = fetch_problem_page(item.url)
                    title, statement_html = extract_problem_statement(raw_html)
                    item.title = title
                    item.statement_html = statement_html
                    item.status = "Ready"
                    self.after(0, self.refresh_cart_list)
                extracted.append((item, item.title, item.statement_html))

            if mode == "merged":
                out_file = Path(target)
                self._ui_update(
                    f"Rendering merged PDF to {out_file.name}...", len(items))
                payload = [(title, stmt_html, it.url)
                           for it, title, stmt_html in extracted]
                full_html = build_printable_html(
                    payload, doc_title="Codeforces Problems Bundle")
                render_html_to_pdf(full_html, out_file)
                self._ui_update(
                    f"Done! PDF saved to: {out_file.resolve()}", len(items) + 1)
                self.after(
                    0,
                    lambda: messagebox.showinfo(
                        "Success",
                        f"{len(items)} problems merged into:\n{out_file.resolve()}",
                        parent=self,
                    ),
                )
            else:
                out_dir = Path(target)
                out_dir.mkdir(parents=True, exist_ok=True)
                saved_files = []
                for idx, (it, title, stmt_html) in enumerate(extracted, start=1):
                    out_file = out_dir / it.default_filename
                    self._ui_update(
                        f"Rendering PDF {idx}/{len(extracted)}: {out_file.name}...", len(items))
                    full_html = build_printable_html(
                        [(title, stmt_html, it.url)], doc_title=title)
                    render_html_to_pdf(full_html, out_file)
                    saved_files.append(out_file.name)

                self._ui_update(
                    f"Done! {len(saved_files)} PDFs saved in {out_dir.resolve()}", len(items) + 1)
                self.after(
                    0,
                    lambda: messagebox.showinfo(
                        "Success",
                        f"{len(saved_files)} PDF files created in folder:\n{out_dir.resolve()}",
                        parent=self,
                    ),
                )
        except Exception as exc:
            self._ui_update(f"Failed: {exc}", 0)
            self.after(0, lambda err=str(exc): messagebox.showerror(
                "Error", err, parent=self))
        finally:
            self.after(0, self._finish_conversion_ui)

    def _ui_update(self, message: str, progress_val: float) -> None:
        self.after(
            0,
            lambda: (
                self.status_label.config(text=message),
                self.progress.configure(value=progress_val),
            ),
        )

    def _finish_conversion_ui(self) -> None:
        self.is_converting = False
        self.convert_btn.config(state="normal", text="Convert to PDF Now")


class CodeforcesCartApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Codeforces Problemset & PDF Converter")
        self.root.geometry("1200x740")
        self.root.minsize(960, 600)

        self.style = ttk.Style(self.root)
        if "clam" in self.style.theme_names():
            self.style.theme_use("clam")

        self.config = load_config()
        self.user_handle: str = str(self.config.get("handle", "")).strip()
        saved_theme = str(self.config.get("theme", "light")).lower()
        self.theme_name: str = saved_theme if saved_theme in THEMES else "light"

        self.all_problems: list[ProblemsetEntry] = []
        self.filtered_problems: list[ProblemsetEntry] = []
        self.all_tags: list[str] = []
        self.solved_set: set[tuple[int, str]] = set()
        self.current_page = 0

        self.cart: list[ProblemItem] = []
        self.cart_window: CartWindow | None = None

        self._build_ui()
        self.apply_theme()
        self._startup_load()

    def _build_ui(self) -> None:
        self.navbar = tk.Frame(self.root, padx=20, pady=13)
        self.navbar.pack(fill="x")

        brand_box = tk.Frame(self.navbar, bg=THEMES[self.theme_name]["navbar"])
        brand_box.pack(side="left")
        self.brand_box = brand_box

        self.brand_title = tk.Label(
            brand_box,
            text="Codeforces Problemset to PDF",
            font=("Segoe UI", 15, "bold"),
            fg="#ffffff",
        )
        self.brand_title.pack(side="left")

        self.brand_badge = tk.Label(
            brand_box,
            text="PRO",
            font=("Segoe UI", 8, "bold"),
            fg="#0f172a",
            bg="#38bdf8",
            padx=6,
            pady=2,
        )
        self.brand_badge.pack(side="left", padx=(8, 0))

        self.cart_btn = tk.Button(
            self.navbar,
            text="🛒 Cart (0)",
            font=("Segoe UI", 10, "bold"),
            fg="#111827",
            activeforeground="#111827",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            command=self.open_cart_window,
        )
        self.cart_btn.pack(side="right")

        self.theme_btn = tk.Button(
            self.navbar,
            text="🌙 Dark Mode",
            font=("Segoe UI", 9, "bold"),
            fg="#e2e8f0",
            activeforeground="#ffffff",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.toggle_theme,
        )
        self.theme_btn.pack(side="right", padx=(0, 10))

        self.account_btn = tk.Button(
            self.navbar,
            text=self._account_button_text(),
            font=("Segoe UI", 9, "bold"),
            fg="#e2e8f0",
            activeforeground="#ffffff",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
            command=self.prompt_change_handle,
        )
        self.account_btn.pack(side="right", padx=(0, 8))

        self.refresh_btn = tk.Button(
            self.navbar,
            text="↻ Refresh",
            font=("Segoe UI", 9),
            fg="#ffffff",
            activeforeground="#ffffff",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
            command=self._refresh_all_data,
        )
        self.refresh_btn.pack(side="right", padx=(0, 8))

        self.body = tk.Frame(self.root)
        self.body.pack(fill="both", expand=True, padx=16, pady=16)

        self.sidebar = tk.Frame(self.body, width=290,
                                highlightthickness=1, padx=16, pady=16)
        self.sidebar.pack(side="left", fill="y", padx=(0, 16))
        self.sidebar.pack_propagate(False)

        self.acc_heading = tk.Label(
            self.sidebar,
            text="Account Personalization",
            font=("Segoe UI", 11, "bold"),
        )
        self.acc_heading.pack(anchor="w")

        self.account_status_lbl = tk.Label(
            self.sidebar,
            text="Account not set",
            font=("Segoe UI", 9),
            wraplength=250,
            justify="left",
        )
        self.account_status_lbl.pack(anchor="w", pady=(4, 8))

        self.hide_solved_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            self.sidebar,
            text="Hide solved problems",
            variable=self.hide_solved_var,
            command=self.apply_filters,
        ).pack(anchor="w", pady=(0, 12))

        ttk.Separator(self.sidebar, orient="horizontal").pack(
            fill="x", pady=(0, 12))

        self.filter_heading = tk.Label(
            self.sidebar,
            text="Filter Problemset",
            font=("Segoe UI", 11, "bold"),
        )
        self.filter_heading.pack(anchor="w", pady=(0, 8))

        self.lbl_search = tk.Label(
            self.sidebar, text="Search Title / Code:", font=("Segoe UI", 9))
        self.lbl_search.pack(anchor="w")
        self.search_var = tk.StringVar()
        search_entry = ttk.Entry(self.sidebar, textvariable=self.search_var)
        search_entry.pack(fill="x", pady=(3, 10))
        search_entry.bind("<Return>", lambda _e: self.apply_filters())

        self.lbl_rating = tk.Label(
            self.sidebar, text="Rating Range:", font=("Segoe UI", 9))
        self.lbl_rating.pack(anchor="w")
        self.rating_row = tk.Frame(self.sidebar)
        self.rating_row.pack(fill="x", pady=(3, 6))

        self.min_rating_var = tk.StringVar()
        self.max_rating_var = tk.StringVar()
        min_e = ttk.Entry(
            self.rating_row, textvariable=self.min_rating_var, width=9)
        min_e.pack(side="left")
        min_e.bind("<Return>", lambda _e: self.apply_filters())

        self.lbl_to = tk.Label(self.rating_row, text=" to ")
        self.lbl_to.pack(side="left")

        max_e = ttk.Entry(
            self.rating_row, textvariable=self.max_rating_var, width=9)
        max_e.pack(side="left")
        max_e.bind("<Return>", lambda _e: self.apply_filters())

        self.include_unrated_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            self.sidebar,
            text="Include unrated problems",
            variable=self.include_unrated_var,
            command=self.apply_filters,
        ).pack(anchor="w", pady=(0, 10))

        self.lbl_tags = tk.Label(
            self.sidebar,
            text="Select Tags (Click for multiple):",
            font=("Segoe UI", 9),
        )
        self.lbl_tags.pack(anchor="w")

        self.tag_box_frame = tk.Frame(self.sidebar)
        self.tag_box_frame.pack(fill="both", expand=True, pady=(4, 12))

        self.tag_listbox = tk.Listbox(
            self.tag_box_frame,
            selectmode="multiple",
            exportselection=False,
            font=("Segoe UI", 9),
            activestyle="none",
            bd=0,
            highlightthickness=1,
        )
        tag_sb = ttk.Scrollbar(
            self.tag_box_frame, orient="vertical", command=self.tag_listbox.yview)
        self.tag_listbox.configure(yscrollcommand=tag_sb.set)
        self.tag_listbox.pack(side="left", fill="both", expand=True)
        tag_sb.pack(side="right", fill="y")

        self.filter_btns = tk.Frame(self.sidebar)
        self.filter_btns.pack(fill="x")

        self.apply_filter_btn = tk.Button(
            self.filter_btns,
            text="Apply Filter",
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            activeforeground="#ffffff",
            relief="flat",
            pady=7,
            cursor="hand2",
            command=self.apply_filters,
        )
        self.apply_filter_btn.pack(side="left", fill="x", expand=True)

        ttk.Button(self.filter_btns, text="Reset",
                   command=self.reset_filters).pack(side="left", padx=(6, 0))

        self.right_panel = tk.Frame(self.body)
        self.right_panel.pack(side="left", fill="both", expand=True)

        self.manual_card = tk.Frame(
            self.right_panel, highlightthickness=1, padx=16, pady=12)
        self.manual_card.pack(fill="x", pady=(0, 14))

        self.lbl_manual = tk.Label(
            self.manual_card,
            text="Add Problem Manually (URL or ID such as 1A or 1900B1):",
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_manual.pack(anchor="w", pady=(0, 6))

        self.input_row = tk.Frame(self.manual_card)
        self.input_row.pack(fill="x")

        self.input_var = tk.StringVar()
        self.entry = ttk.Entry(
            self.input_row, textvariable=self.input_var, font=("Segoe UI", 10))
        self.entry.pack(side="left", fill="x", expand=True, ipady=4)
        self.entry.bind("<Return>", lambda _e: self.add_manual_problem())

        self.add_manual_btn = tk.Button(
            self.input_row,
            text="+ Add to Cart",
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            activeforeground="#ffffff",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            command=self.add_manual_problem,
        )
        self.add_manual_btn.pack(side="left", padx=(10, 0))

        self.feedback_label = tk.Label(
            self.manual_card,
            text="Select problems from the table below or enter a URL/ID above.",
            font=("Segoe UI", 9),
        )
        self.feedback_label.pack(anchor="w", pady=(6, 0))

        self.table_card = tk.Frame(
            self.right_panel, highlightthickness=1, padx=16, pady=14)
        self.table_card.pack(fill="both", expand=True)

        self.table_header = tk.Frame(self.table_card)
        self.table_header.pack(fill="x", pady=(0, 10))

        self.list_info_lbl = tk.Label(
            self.table_header,
            text="Loading problemset from Codeforces API...",
            font=("Segoe UI", 10, "bold"),
        )
        self.list_info_lbl.pack(side="left")

        self.add_selected_btn = tk.Button(
            self.table_header,
            text="+ Add Selected to Cart",
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            activeforeground="#ffffff",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
            command=self.add_selected_from_table,
        )
        self.add_selected_btn.pack(side="right")

        self.tree_frame = tk.Frame(self.table_card)
        self.tree_frame.pack(fill="both", expand=True)

        cols = ("code", "title", "rating", "solved", "tags")
        self.problem_tree = ttk.Treeview(
            self.tree_frame, columns=cols, show="headings", selectmode="extended")
        self.problem_tree.heading("code", text="Code")
        self.problem_tree.heading("title", text="Problem Title")
        self.problem_tree.heading("rating", text="Rating")
        self.problem_tree.heading("solved", text="Solved")
        self.problem_tree.heading("tags", text="Tags")

        self.problem_tree.column("code", width=85, anchor="center")
        self.problem_tree.column("title", width=280, anchor="w")
        self.problem_tree.column("rating", width=75, anchor="center")
        self.problem_tree.column("solved", width=105, anchor="e")
        self.problem_tree.column("tags", width=265, anchor="w")

        tree_sb = ttk.Scrollbar(
            self.tree_frame, orient="vertical", command=self.problem_tree.yview)
        self.problem_tree.configure(yscrollcommand=tree_sb.set)
        self.problem_tree.pack(side="left", fill="both", expand=True)
        tree_sb.pack(side="right", fill="y")

        self.problem_tree.bind(
            "<Double-1>", lambda _e: self.add_selected_from_table())

        self.pag_bar = tk.Frame(self.table_card, pady=10)
        self.pag_bar.pack(fill="x")

        self.prev_btn = ttk.Button(
            self.pag_bar, text="<< Previous", command=self._prev_page)
        self.prev_btn.pack(side="left")

        self.page_lbl = tk.Label(
            self.pag_bar, text="Page 1 / 1", font=("Segoe UI", 9))
        self.page_lbl.pack(side="left", padx=12)

        self.next_btn = ttk.Button(
            self.pag_bar, text="Next >>", command=self._next_page)
        self.next_btn.pack(side="left")

        self.tip_lbl = tk.Label(
            self.pag_bar,
            text="Tip: Double-click any row to add it directly to the cart.",
            font=("Segoe UI", 8),
        )
        self.tip_lbl.pack(side="right")

    def toggle_theme(self) -> None:
        self.theme_name = "dark" if self.theme_name == "light" else "light"
        self.config["theme"] = self.theme_name
        save_config(self.config)
        self.apply_theme()

    def apply_theme(self) -> None:
        t = THEMES[self.theme_name]

        self.style.configure(
            ".", background=t["surface"], foreground=t["text"], font=("Segoe UI", 9))
        self.style.configure(
            "TEntry",
            fieldbackground=t["entry_bg"],
            foreground=t["entry_fg"],
            bordercolor=t["border"],
            insertcolor=t["text"],
        )
        self.style.configure(
            "TButton",
            background=t["surface_alt"],
            foreground=t["text"],
            bordercolor=t["border"],
            padding=(10, 5),
        )
        self.style.map(
            "TButton",
            background=[("active", t["border"]), ("disabled", t["surface"])],
            foreground=[("disabled", t["text_muted"])],
        )
        self.style.configure(
            "TCheckbutton", background=t["surface"], foreground=t["text"])
        self.style.map("TCheckbutton", background=[("active", t["surface"])])
        self.style.configure(
            "TRadiobutton", background=t["surface"], foreground=t["text"])
        self.style.map("TRadiobutton", background=[("active", t["surface"])])
        self.style.configure("TSeparator", background=t["border"])
        self.style.configure(
            "TProgressbar",
            troughcolor=t["surface_alt"],
            background=t["accent_blue"],
            bordercolor=t["border"],
        )
        self.style.configure(
            "Treeview",
            background=t["tree_bg"],
            foreground=t["text"],
            fieldbackground=t["tree_bg"],
            bordercolor=t["border"],
            rowheight=28,
            font=("Segoe UI", 9),
        )
        self.style.configure(
            "Treeview.Heading",
            background=t["tree_header_bg"],
            foreground=t["tree_header_fg"],
            bordercolor=t["border"],
            font=("Segoe UI", 9, "bold"),
            padding=(6, 6),
        )
        self.style.map(
            "Treeview.Heading",
            background=[("active", t["border"])],
        )
        self.style.map(
            "Treeview",
            background=[("selected", t["tree_sel_bg"])],
            foreground=[("selected", t["tree_sel_fg"])],
        )

        self.root.configure(bg=t["bg"])
        self.navbar.configure(bg=t["navbar"])
        self.brand_box.configure(bg=t["navbar"])
        self.brand_title.configure(bg=t["navbar"], fg="#ffffff")

        self.theme_btn.configure(
            text=t["theme_btn_text"], bg=t["navbar_btn"], activebackground=t["navbar_btn_hover"])
        bind_hover(self.theme_btn, t["navbar_btn"], t["navbar_btn_hover"])

        self.account_btn.configure(
            bg=t["navbar_btn"], activebackground=t["navbar_btn_hover"])
        bind_hover(self.account_btn, t["navbar_btn"], t["navbar_btn_hover"])

        self.refresh_btn.configure(
            bg=t["navbar_btn"], activebackground=t["navbar_btn_hover"])
        bind_hover(self.refresh_btn, t["navbar_btn"], t["navbar_btn_hover"])

        self.cart_btn.configure(
            bg=t["accent_amber"], activebackground=t["accent_amber_hover"])
        bind_hover(self.cart_btn, t["accent_amber"], t["accent_amber_hover"])

        self.body.configure(bg=t["bg"])
        self.sidebar.configure(
            bg=t["surface"], highlightbackground=t["border"])
        self.acc_heading.configure(bg=t["surface"], fg=t["text"])
        self.account_status_lbl.configure(
            bg=t["surface"],
            fg=t["success_fg"] if self.user_handle and self.solved_set else t["text_secondary"],
        )
        self.filter_heading.configure(bg=t["surface"], fg=t["text"])
        self.lbl_search.configure(bg=t["surface"], fg=t["text_secondary"])
        self.lbl_rating.configure(bg=t["surface"], fg=t["text_secondary"])
        self.rating_row.configure(bg=t["surface"])
        self.lbl_to.configure(bg=t["surface"], fg=t["text_secondary"])
        self.lbl_tags.configure(bg=t["surface"], fg=t["text_secondary"])
        self.tag_box_frame.configure(bg=t["surface"])
        self.tag_listbox.configure(
            bg=t["entry_bg"],
            fg=t["entry_fg"],
            selectbackground=t["accent_blue"],
            selectforeground="#ffffff",
            highlightbackground=t["border"],
        )
        self.filter_btns.configure(bg=t["surface"])
        self.apply_filter_btn.configure(
            bg=t["accent_blue"], activebackground=t["accent_blue_hover"])
        bind_hover(self.apply_filter_btn,
                   t["accent_blue"], t["accent_blue_hover"])

        self.right_panel.configure(bg=t["bg"])
        self.manual_card.configure(
            bg=t["surface"], highlightbackground=t["border"])
        self.lbl_manual.configure(bg=t["surface"], fg=t["text"])
        self.input_row.configure(bg=t["surface"])
        self.add_manual_btn.configure(
            bg=t["accent_green"], activebackground=t["accent_green_hover"])
        bind_hover(self.add_manual_btn,
                   t["accent_green"], t["accent_green_hover"])
        self.feedback_label.configure(bg=t["surface"], fg=t["text_muted"])

        self.table_card.configure(
            bg=t["surface"], highlightbackground=t["border"])
        self.table_header.configure(bg=t["surface"])
        self.list_info_lbl.configure(bg=t["surface"], fg=t["text"])
        self.add_selected_btn.configure(
            bg=t["accent_green"], activebackground=t["accent_green_hover"])
        bind_hover(self.add_selected_btn,
                   t["accent_green"], t["accent_green_hover"])
        self.tree_frame.configure(bg=t["surface"])
        self.pag_bar.configure(bg=t["surface"])
        self.page_lbl.configure(bg=t["surface"], fg=t["text_secondary"])
        self.tip_lbl.configure(bg=t["surface"], fg=t["text_muted"])

        self.problem_tree.tag_configure(
            "even", background=t["tree_bg"], foreground=t["text"])
        self.problem_tree.tag_configure(
            "odd", background=t["tree_odd"], foreground=t["text"])

        if self.cart_window is not None and self.cart_window.winfo_exists():
            self.cart_window.apply_theme()

    def _account_button_text(self) -> str:
        return f"👤 {self.user_handle}" if self.user_handle else "👤 Sign In"

    def _startup_load(self) -> None:
        self._refresh_all_data()
        if not self.user_handle:
            self.root.after(
                300, lambda: self.prompt_change_handle(initial=True))

    def _refresh_all_data(self) -> None:
        self.list_info_lbl.config(
            text="Fetching problemset from Codeforces API...")
        threading.Thread(target=self._load_problemset_worker,
                         daemon=True).start()
        if self.user_handle:
            self.account_status_lbl.config(
                text=f"Loading solved history for '{self.user_handle}'...")
            threading.Thread(target=self._load_user_solved_worker, args=(
                self.user_handle,), daemon=True).start()

    def _load_problemset_worker(self) -> None:
        try:
            entries, tags = fetch_problemset_from_api()
            self.root.after(
                0, lambda: self._on_problemset_loaded(entries, tags))
        except Exception as exc:
            self.root.after(
                0,
                lambda err=str(exc): self.list_info_lbl.config(
                    text=f"Failed to load problemset: {err}"),
            )

    def _on_problemset_loaded(self, entries: list[ProblemsetEntry], tags: list[str]) -> None:
        self.all_problems = entries
        self.all_tags = tags

        self.tag_listbox.delete(0, tk.END)
        for tag in tags:
            self.tag_listbox.insert(tk.END, tag)

        self.apply_filters()

    def _load_user_solved_worker(self, handle: str, save_on_success: bool = False) -> None:
        try:
            solved = fetch_user_solved_problems(handle)
            self.root.after(0, lambda: self._on_user_solved_loaded(
                handle, solved, save_on_success))
        except Exception as exc:
            self.root.after(0, lambda err=str(
                exc): self._on_user_load_failed(handle, err))

    def _on_user_solved_loaded(self, handle: str, solved: set[tuple[int, str]], save_on_success: bool) -> None:
        t = THEMES[self.theme_name]
        self.user_handle = handle
        self.solved_set = solved
        if save_on_success:
            self.config["handle"] = handle
            save_config(self.config)

        self.account_btn.config(text=self._account_button_text())
        self.account_status_lbl.config(
            text=f"Active account: {handle}\n({len(solved):,} problems solved)",
            fg=t["success_fg"],
        )
        self.apply_filters()

    def _on_user_load_failed(self, handle: str, err: str) -> None:
        t = THEMES[self.theme_name]
        self.account_status_lbl.config(
            text=f"Failed to load '{handle}': {err}", fg=t["error_fg"])
        messagebox.showerror(
            "Account Error", f"Could not load account '{handle}':\n{err}", parent=self.root)

    def prompt_change_handle(self, initial: bool = False) -> None:
        prompt_text = (
            "Enter your Codeforces handle so solved problems are automatically hidden:"
            if initial
            else "Enter a new Codeforces handle:"
        )
        new_handle = simpledialog.askstring(
            "Codeforces Account",
            prompt_text,
            initialvalue=self.user_handle,
            parent=self.root,
        )
        if new_handle is None:
            return
        new_handle = new_handle.strip()
        if not new_handle:
            return

        t = THEMES[self.theme_name]
        self.account_status_lbl.config(
            text=f"Verifying account '{new_handle}'...", fg=t["text_secondary"])
        threading.Thread(
            target=self._load_user_solved_worker,
            args=(new_handle, True),
            daemon=True,
        ).start()

    def apply_filters(self) -> None:
        if not self.all_problems:
            return

        query = self.search_var.get().strip().lower()
        min_r_str = self.min_rating_var.get().strip()
        max_r_str = self.max_rating_var.get().strip()

        min_r: int | None = None
        max_r: int | None = None
        try:
            if min_r_str:
                min_r = int(min_r_str)
            if max_r_str:
                max_r = int(max_r_str)
        except ValueError:
            messagebox.showwarning(
                "Rating Filter", "Rating values must be integers (e.g. 800).", parent=self.root)
            return

        selected_indices = self.tag_listbox.curselection()
        selected_tags = {self.all_tags[i] for i in selected_indices}
        hide_solved = self.hide_solved_var.get()
        include_unrated = self.include_unrated_var.get()

        result: list[ProblemsetEntry] = []

        for prob in self.all_problems:
            if hide_solved and (prob.contest_id, prob.index) in self.solved_set:
                continue

            if query and query not in prob.code.lower() and query not in prob.name.lower():
                continue

            if prob.rating is None:
                if not include_unrated and (min_r is not None or max_r is not None):
                    continue
            else:
                if min_r is not None and prob.rating < min_r:
                    continue
                if max_r is not None and prob.rating > max_r:
                    continue

            if selected_tags and not selected_tags.issubset(prob.tags):
                continue

            result.append(prob)

        self.filtered_problems = result
        self.current_page = 0
        self._render_problem_page()

    def reset_filters(self) -> None:
        self.search_var.set("")
        self.min_rating_var.set("")
        self.max_rating_var.set("")
        self.include_unrated_var.set(False)
        self.tag_listbox.selection_clear(0, tk.END)
        self.apply_filters()

    def _render_problem_page(self) -> None:
        for row in self.problem_tree.get_children():
            self.problem_tree.delete(row)

        total = len(self.filtered_problems)
        total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        self.current_page = max(0, min(self.current_page, total_pages - 1))

        start = self.current_page * PAGE_SIZE
        end = min(start + PAGE_SIZE, total)

        for offset, idx in enumerate(range(start, end)):
            p = self.filtered_problems[idx]
            rating_str = str(p.rating) if p.rating is not None else "-"
            tags_str = ", ".join(p.tags)
            tag = "even" if offset % 2 == 0 else "odd"
            self.problem_tree.insert(
                "",
                "end",
                iid=str(idx),
                values=(p.code, p.name, rating_str,
                        f"{p.solved_count:,}", tags_str),
                tags=(tag,),
            )

        info_text = f"Showing {total:,} problems"
        if self.user_handle and self.hide_solved_var.get():
            info_text += f" (solved by {self.user_handle} hidden)"
        self.list_info_lbl.config(text=info_text)

        self.page_lbl.config(
            text=f"Page {self.current_page + 1} / {total_pages}")
        self.prev_btn.config(
            state="normal" if self.current_page > 0 else "disabled")
        self.next_btn.config(
            state="normal" if self.current_page < total_pages - 1 else "disabled")

    def _prev_page(self) -> None:
        if self.current_page > 0:
            self.current_page -= 1
            self._render_problem_page()

    def _next_page(self) -> None:
        total_pages = max(
            1, (len(self.filtered_problems) + PAGE_SIZE - 1) // PAGE_SIZE)
        if self.current_page < total_pages - 1:
            self.current_page += 1
            self._render_problem_page()

    def add_selected_from_table(self) -> None:
        t = THEMES[self.theme_name]
        selected = self.problem_tree.selection()
        if not selected:
            messagebox.showinfo(
                "No Selection", "Please select at least 1 problem from the list first.", parent=self.root)
            return

        added_count = 0
        dup_count = 0
        for iid in selected:
            entry = self.filtered_problems[int(iid)]
            if any(item.url == entry.url for item in self.cart):
                dup_count += 1
                continue

            item = ProblemItem(
                raw_input=entry.code,
                url=entry.url,
                default_filename=entry.default_filename,
                title=f"{entry.index}. {entry.name}",
                status="Ready to fetch",
            )
            self.cart.append(item)
            added_count += 1
            threading.Thread(target=self._prefetch_item,
                             args=(item,), daemon=True).start()

        if added_count > 0:
            msg = f"Added {added_count} problem(s) to cart."
            if dup_count:
                msg += f" ({dup_count} already in cart)"
            self.feedback_label.config(text=msg, fg=t["success_fg"])
        else:
            self.feedback_label.config(
                text="All selected problems are already in your cart.", fg=t["warn_fg"])

        self._sync_views()

    def add_manual_problem(self) -> None:
        t = THEMES[self.theme_name]
        raw = self.input_var.get().strip()
        if not raw:
            return

        try:
            url, default_filename = parse_problem_input(raw)
        except ValueError as exc:
            messagebox.showerror("Invalid Input", str(exc), parent=self.root)
            return

        if any(item.url == url for item in self.cart):
            self.feedback_label.config(
                text=f"'{default_filename}' is already in your cart.",
                fg=t["warn_fg"],
            )
            self.input_var.set("")
            return

        item = ProblemItem(
            raw_input=raw,
            url=url,
            default_filename=default_filename,
            title="Fetching problem title...",
            status="Loading...",
        )
        self.cart.append(item)
        self.input_var.set("")
        self.feedback_label.config(
            text=f"Added '{raw}' to cart!",
            fg=t["success_fg"],
        )
        self._sync_views()

        threading.Thread(target=self._prefetch_item,
                         args=(item,), daemon=True).start()

    def _prefetch_item(self, item: ProblemItem) -> None:
        try:
            raw_html = fetch_problem_page(item.url)
            title, statement_html = extract_problem_statement(raw_html)
            item.title = title
            item.statement_html = statement_html
            item.status = "Ready"
        except Exception as exc:
            if item.title == "Fetching problem title...":
                item.title = item.default_filename.replace(".pdf", "")
            item.status = "Fetch on convert"
            print(f"[Info] Prefetch {item.url} failed: {exc}", file=sys.stderr)
        finally:
            self.root.after(0, self._sync_views)

    def remove_from_cart(self, idx: int) -> None:
        t = THEMES[self.theme_name]
        if 0 <= idx < len(self.cart):
            removed = self.cart.pop(idx)
            self.feedback_label.config(
                text=f"Removed '{removed.default_filename}' from cart.",
                fg=t["text_muted"],
            )
            self._sync_views()

    def clear_cart(self) -> None:
        t = THEMES[self.theme_name]
        self.cart.clear()
        self.feedback_label.config(text="Cart cleared.", fg=t["text_muted"])
        self._sync_views()

    def _sync_views(self) -> None:
        self.cart_btn.config(text=f"🛒 Cart ({len(self.cart)})")
        if self.cart_window is not None and self.cart_window.winfo_exists():
            self.cart_window.refresh_cart_list()

    def open_cart_window(self) -> None:
        if self.cart_window is not None and self.cart_window.winfo_exists():
            self.cart_window.lift()
            self.cart_window.focus_force()
            self.cart_window.refresh_cart_list()
        else:
            self.cart_window = CartWindow(self)


def launch_gui() -> None:
    root = tk.Tk()
    CodeforcesCartApp(root)
    root.mainloop()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert Codeforces problems to PDF (Problemset + Cart GUI or CLI)."
    )
    parser.add_argument(
        "problem",
        nargs="?",
        help="Optional: problem URL or ID for direct CLI conversion.",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output PDF file path for CLI mode.",
    )
    args = parser.parse_args()

    if args.problem:
        try:
            convert_problem_to_pdf(args.problem, args.output)
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
    else:
        launch_gui()


if __name__ == "__main__":
    main()
