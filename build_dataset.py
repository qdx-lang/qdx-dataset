import argparse
import hashlib
import json
import random
import re
import subprocess
import tempfile
from pathlib import Path

SYSTEM_PROMPT = (
    "You are an expert programmer in the qdx programming language. "
    "Follow all qdx rules strictly: no comments (no //, #, or /* */), "
    "no loops (use tail recursion instead), all values are immutable "
    "(use `let` shadowing or `record with { ... }` for updates), "
    "blocks end with a result expression without a trailing semicolon, "
    "no trailing commas anywhere, boolean operators are `and`/`or`/`not`, "
    "string/bytes concatenation uses `++` with explicit `.to_text()`, "
    "record and union fields must be named on construction, "
    "functions with a first parameter named `self` are called with a dot "
    "(NEVER write `impl Type { ... }` for inherent methods; `impl` is ONLY for traits — "
    "always write dot-called methods as top-level `fn name(self: Type, ...)`), "
    "do not invent list methods like `reduce`, `filter`, or `map` "
    "(use `match` on `nil()` and `cons(head, tail)` with tail recursion), "
    "`list[T]`, `maybe[T]` (`missing()`, `found(value: ...)`), and `result[T, E]` "
    "(`ok(value: ...)`, `err(error: ...)`, with `?` to return an error early) "
    "are built into `core` so never redefine them, "
    "generic functions are written `fn name[T: trait](...)`, "
    "and there are no imports: bare names resolve in the file's directory, then `core`, "
    "then the root of `std`, and anything else uses a `name@dir/path` address."
)

MAX_TOTAL_CHARS = 12000
MAX_COMPILER_FN_EXAMPLES = 350
MAX_DOC_SECTION_CHARS = 5500
MIN_DOC_SECTION_CHARS = 120

DOC_SKIP_PAGES = {"project/changelog.md"}

CASE_STREAMS = ("stdin", "stdout", "stderr")

VALIDATION_PERCENT = 5
SPLITS = ("train", "validation")

SOURCE_DIRS = ["core", "std", "engine", "examples", "tasks", "benches", "compiler"]


def make_example(category: str, user_msg: str, assistant_msg: str) -> dict:
    return {
        "category": category,
        "source": "",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg.strip()},
            {"role": "assistant", "content": assistant_msg.strip()},
        ],
    }


def tag_source(examples: list[dict], source: str) -> list[dict]:
    """Record the qdx repo path an example came from, unless it already has one."""
    for ex in examples:
        if not ex["source"]:
            ex["source"] = source
    return examples


def strip_frontmatter(md_text: str) -> tuple[str, str]:
    title = ""
    body = md_text
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", md_text, re.DOTALL)
    if m:
        fm = m.group(1)
        tm = re.search(r"^title:\s*(.+)$", fm, re.M)
        if tm:
            title = tm.group(1).strip().strip("\"'")
        body = md_text[m.end() :]
    return title, body


def clean_hugo_markdown(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\(\{\{<[^>]+>\}\}\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\(#[^)]+\)", r"\1", text)
    text = re.sub(r"\{\{[<%].*?[%>]\}\}", "", text)
    # Convert doc-only ```status / ```output blocks into clean prose for natural Q&A
    text = re.sub(
        r"```status\s*\n(.*?)\n```",
        lambda m: f"Exit status: `{m.group(1).strip()}`",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(
        r"```output\s*\n(.*?)\n```",
        lambda m: f"Output:\n```text\n{m.group(1).strip()}\n```",
        text,
        flags=re.DOTALL,
    )
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def format_qdx_files(files: dict[str, str]) -> str:
    if len(files) == 1:
        fname, content = next(iter(files.items()))
        if fname == "main.qdx":
            return f"```qdx\n{content}\n```"
        lang = "qdx" if fname.endswith(".qdx") else "text"
        return f"File: `{fname}`\n```{lang}\n{content}\n```"

    parts = []
    for fname, content in files.items():
        lang = "qdx" if fname.endswith(".qdx") else "text"
        parts.append(f"File: `{fname}`\n```{lang}\n{content}\n```")
    return "\n\n".join(parts)


def split_markdown_sections(body: str, page_title: str = "") -> list[dict]:
    """Split a page into sections at `##`/`###` headings.

    Text before the first heading belongs to a section named after the page,
    since many pages are a single topic with no headings at all.
    """
    sections = []
    in_fence = False
    current_h2 = page_title
    current_h3 = ""
    buf: list[str] = []

    def flush():
        text = "\n".join(buf).strip()
        if text and (current_h2 or current_h3):
            sections.append(
                {
                    "page": page_title,
                    "h2": current_h2,
                    "h3": current_h3,
                    "heading": current_h3 or current_h2,
                    "content": text,
                }
            )

    for line in body.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            m2 = re.match(r"^##\s+(.+)$", line)
            m3 = re.match(r"^###\s+(.+)$", line)
            if m2:
                flush()
                current_h2 = m2.group(1).strip()
                current_h3 = ""
                buf = []
                continue
            if m3:
                flush()
                current_h3 = m3.group(1).strip()
                buf = []
                continue
        buf.append(line)
    flush()
    return sections


def split_long_text(text: str, limit: int) -> list[str]:
    """Split text at blank lines outside code fences into chunks of at most `limit` chars."""
    blocks: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
        if not in_fence and not line.strip() and buf:
            blocks.append("\n".join(buf).strip())
            buf = []
            continue
        buf.append(line)
    if buf:
        blocks.append("\n".join(buf).strip())

    chunks: list[str] = []
    current = ""
    for block in blocks:
        if not block:
            continue
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit or not current:
            current = candidate
        else:
            chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks


def section_topic(sec: dict) -> str:
    heading = sec["heading"]
    page = sec["page"]
    if sec["h3"] and sec["h2"] and sec["h2"] != page:
        heading = f"{sec['h2']}: {sec['h3']}"
    if page and heading != page:
        return f"'{heading}' ({page})"
    return f"'{heading}'"


def doc_question(area: str, page_file: str, sec: dict) -> str:
    topic = section_topic(sec)
    if page_file == "guides/differences.md":
        return f"In qdx, how do you handle '{sec['heading']}' when coming from other programming languages?"
    if page_file == "guides/patterns.md":
        return f"What is the idiomatic qdx pattern for '{sec['heading']}'? Show a complete example."
    if page_file == "guides/engine.md":
        return f"Explain {topic} in the qdx engine."
    if area == "learn":
        return f"I'm learning qdx. Explain {topic}."
    if area == "language":
        return f"What does the qdx language reference say about {topic}?"
    if area == "library":
        return f"Explain the qdx standard/core library section {topic} with examples."
    if area == "tools":
        return f"How does {topic} work in the qdx CLI?"
    if area == "internals":
        return f"How does the qdx compiler work internally regarding {topic}?"
    if area == "project":
        return f"What should I know about {topic} in the qdx project?"
    if area == "errors":
        return f"What does the qdx documentation say about the error {topic}?"
    return f"Explain {topic} in the qdx programming language."


DOC_BLOCK_RE = re.compile(
    r"```qdx[ \t]*\n(.*?)\n```(?:[ \t]*\n+```(output|status|error|stops)[ \t]*\n(.*?)\n```)?",
    re.DOTALL,
)


def error_label(kind: str) -> str:
    return "compile-time error" if kind == "error" else "runtime stop message"


def parse_error_section(sec: dict) -> list[dict]:
    """An errors/ page section: heading is the message, then code, the message, and the fix."""
    examples = []
    raw = sec["content"]
    for m in DOC_BLOCK_RE.finditer(raw):
        code = m.group(1).strip()
        kind = m.group(2)
        expected = m.group(3).strip() if m.group(3) else None
        if not code or kind not in ("error", "stops") or not expected:
            continue
        fix = clean_hugo_markdown(raw[m.end() :])
        if "```qdx" in fix:
            fix = fix.split("```qdx")[0].strip()

        label = error_label(kind)
        answer = f"```text\n{expected}\n```"
        if fix:
            answer += f"\n\n{fix}"
        examples.append(
            make_example(
                "doc_error_explain",
                f"What {label} does the qdx compiler/runtime produce for this code, and how should it be fixed?\n\n"
                f"```qdx\n{code}\n```",
                answer,
            )
        )

        if fix:
            examples.append(
                make_example(
                    "doc_error_lookup",
                    f"I got this qdx {label}:\n\n```text\n{expected}\n```\n\n"
                    "What kind of code causes it, and how do I fix it?",
                    f"Code like this produces it:\n\n```qdx\n{code}\n```\n\n{fix}",
                )
            )
    return examples


def parse_doc_code_blocks(sec: dict) -> list[dict]:
    examples = []
    raw = sec["content"]
    heading = sec["heading"]
    for m in DOC_BLOCK_RE.finditer(raw):
        code = m.group(1).strip()
        kind = m.group(2)
        expected = m.group(3).strip() if m.group(3) else None
        if not code:
            continue

        if kind in ("error", "stops") and expected:
            examples.append(
                make_example(
                    "doc_error_explain",
                    f"What {error_label(kind)} does the qdx compiler/runtime produce for this code?\n\n"
                    f"```qdx\n{code}\n```",
                    f"```text\n{expected}\n```",
                )
            )
            continue

        if kind not in ("output", "status") or expected is None:
            continue

        before_prose = clean_hugo_markdown(raw[: m.start()])
        if "```" in before_prose:
            before_prose = before_prose.rsplit("```", 1)[1]
        paragraphs = [p.strip() for p in before_prose.split("\n\n") if p.strip()]
        context_para = paragraphs[-1] if paragraphs else ""
        if len(context_para) > 350:
            context_para = context_para[:347].rsplit(" ", 1)[0] + "..."

        label = "standard output (stdout)" if kind == "output" else "exit status"
        examples.append(
            make_example(
                "doc_predict",
                f"What is the {label} when the following qdx program is compiled and run?\n\n"
                f"```qdx\n{code}\n```",
                f"```text\n{expected}\n```",
            )
        )

        if "fn main" not in code:
            continue
        ctx = f"Topic: {heading}"
        if sec["page"] and sec["page"] != heading:
            ctx += f" ({sec['page']})"
        if context_para:
            ctx += f"\nContext: {context_para}"
        if kind == "output":
            prompt = (
                "Write a complete qdx program illustrating the following topic that prints the exact stdout below.\n\n"
                f"{ctx}\n\n"
                f"Expected stdout:\n```text\n{expected}\n```"
            )
        else:
            prompt = (
                f"Write a complete qdx program illustrating the following topic that exits with status `{expected}`.\n\n"
                f"{ctx}"
            )
        examples.append(make_example("doc_codegen", prompt, f"```qdx\n{code}\n```"))
    return examples


def parse_docs_dir(docs_dir: Path) -> list[dict]:
    """Walk docs/content: one folder per area (learn, language, guides, library, tools, errors, ...)."""
    examples = []
    for path in sorted(docs_dir.rglob("*.md")):
        page_file = path.relative_to(docs_dir).as_posix()
        if page_file in DOC_SKIP_PAGES:
            continue
        area = page_file.split("/")[0] if "/" in page_file else ""

        title, body = strip_frontmatter(path.read_text(encoding="utf-8"))
        if not title:
            title = path.stem.replace("-", " ")
        if path.name == "_index.md" and area:
            title = f"{title} overview"

        page_examples: list[dict] = []
        for sec in split_markdown_sections(body, title):
            has_error_blocks = re.search(r"^```(error|stops)\s*$", sec["content"], re.M)

            if area == "errors" and has_error_blocks:
                page_examples.extend(parse_error_section(sec))
                continue

            clean = clean_hugo_markdown(sec["content"])
            if len(clean) >= MIN_DOC_SECTION_CHARS:
                question = doc_question(area, page_file, sec)
                chunks = split_long_text(clean, MAX_DOC_SECTION_CHARS)
                for i, chunk in enumerate(chunks, 1):
                    if len(chunk) < MIN_DOC_SECTION_CHARS or len(chunk) > MAX_DOC_SECTION_CHARS:
                        continue
                    q = question if len(chunks) == 1 else f"{question} (part {i} of {len(chunks)})"
                    page_examples.append(make_example("doc_qa", q, chunk))

            if area != "errors":
                page_examples.extend(parse_doc_code_blocks(sec))

        examples.extend(tag_source(page_examples, f"docs/content/{page_file}"))

    return examples


def load_case_libraries(cases_dir: Path) -> dict[str, dict[str, str]]:
    libs: dict[str, dict[str, str]] = {}
    lib_dir = cases_dir / "libraries"
    if not lib_dir.exists():
        return libs

    sec_header_re = re.compile(r"^--\s+(.+?)\s+--$")
    for case_file in sorted(lib_dir.glob("*.case")):
        sections: dict[str, list[str]] = {}
        current_sec = None
        for line in case_file.read_text(encoding="utf-8").splitlines():
            m = sec_header_re.match(line)
            if m:
                current_sec = m.group(1).strip()
                sections[current_sec] = []
            elif current_sec is not None:
                sections[current_sec].append(line)
        libs[case_file.stem] = {
            k: "\n".join(v).strip()
            for k, v in sections.items()
            if "\n".join(v).strip()
        }
    return libs


def parse_case_file(
    case_text: str, case_name: str, libraries: dict[str, dict[str, str]]
) -> list[dict]:
    examples = []
    lines = case_text.splitlines()
    if len(lines) < 2:
        return examples

    cmd_line = lines[0].strip()
    exit_line = lines[1].strip()

    if not cmd_line.startswith("qdx ") or not re.match(r"^exit\s+\d+$", exit_line):
        return examples

    idx = 2
    used_libs: list[str] = []
    while idx < len(lines) and lines[idx].startswith("uses "):
        used_libs.extend(lines[idx][5:].strip().split())
        idx += 1

    sections: dict[str, list[str]] = {}
    current_sec = None
    sec_header_re = re.compile(r"^--\s+(.+?)\s+--$")

    for line in lines[idx:]:
        m = sec_header_re.match(line)
        if m:
            current_sec = m.group(1).strip()
            sections[current_sec] = []
        elif current_sec is not None:
            sections[current_sec].append(line)

    files = {
        k: "\n".join(v).strip()
        for k, v in sections.items()
        if k not in CASE_STREAMS and "\n".join(v).strip()
    }
    stdin = "\n".join(sections.get("stdin", [])).strip()
    stdout = "\n".join(sections.get("stdout", [])).strip()
    stderr = "\n".join(sections.get("stderr", [])).strip()

    if not files:
        return examples

    lib_files: dict[str, str] = {}
    for lib_name in used_libs:
        if lib_name in libraries:
            lib_files.update(libraries[lib_name])

    all_context_files = {**lib_files, **files}
    formatted_input_files = format_qdx_files(all_context_files)
    formatted_target_files = format_qdx_files(files)
    if stdin:
        formatted_input_files += f"\n\nStandard input:\n```text\n{stdin}\n```"

    is_error_case = bool(stderr)

    outcome_parts = [f"Exit status: `{exit_line}`"]
    if stdout:
        outcome_parts.append(f"Stdout:\n```text\n{stdout}\n```")
    if stderr:
        outcome_parts.append(f"Stderr:\n```text\n{stderr}\n```")

    if is_error_case:
        examples.append(
            make_example(
                "case_error_diagnosis",
                f"What error or runtime stop occurs when running `{cmd_line}` on the following qdx code?\n\n"
                + formatted_input_files,
                "\n\n".join(outcome_parts),
            )
        )
    else:
        examples.append(
            make_example(
                "case_predict",
                f"Predict the exit status and standard output when running `{cmd_line}` on the following qdx code:\n\n"
                + formatted_input_files,
                "\n\n".join(outcome_parts),
            )
        )

    if not is_error_case:
        joined_code = "\n".join(files.values())
        is_low_level_stress = (
            "raw_kernel_call" in joined_code
            or "raw_alloc" in joined_code
            or len(formatted_target_files) > 4000
        )
        short_name = case_name.split("/")[-1].replace("_", " ")
        has_rich_spec = bool(stdout) or len(short_name.split()) >= 5

        if not is_low_level_stress and has_rich_spec:
            spec_parts = [
                f"Goal: Demonstrate that {short_name}.",
                f"Command: `{cmd_line}`",
                f"Expected exit: `{exit_line}`",
            ]
            if stdin:
                spec_parts.append(f"Standard input:\n```text\n{stdin}\n```")
            if stdout:
                spec_parts.append(f"Expected stdout:\n```text\n{stdout}\n```")
            if lib_files:
                spec_parts.append(
                    "Available library files:\n\n" + format_qdx_files(lib_files)
                )

            examples.append(
                make_example(
                    "case_codegen",
                    "Write valid qdx source code matching this specification:\n\n"
                    + "\n\n".join(spec_parts),
                    formatted_target_files,
                )
            )

    return examples


TOP_LEVEL_DECL_RE = re.compile(
    r"^(pub\s+)?(opaque\s+)?"
    r"(fn|record|union|const|trait|impl|component|world|test|ambient|extern|target)\b"
    r"(?:\[[^\]]*\])?\s*(?:mut\s+)?([A-Za-z_]\w*)"
)

# Declarations that end at the end of their line unless a bracket is still open.
LINE_DECL_KINDS = ("const", "ambient")

# Blocks that group other declarations (`extern qdx { ... }`, `target os { ... }`).
# They are skipped whole: their inner declarations are platform glue without bodies.
GROUPING_KINDS = ("extern", "target")


def scan_decl_end(lines: list[str], start_idx: int, kind: str) -> int:
    """Return the index of the last line of the declaration starting at `start_idx`."""
    depth = 0
    seen_brace = False
    in_str = False
    in_char = False
    escape = False
    end_idx = start_idx

    while end_idx < len(lines):
        for ch in lines[end_idx]:
            if escape:
                escape = False
                continue
            if in_str:
                if ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if in_char:
                if ch == "\\":
                    escape = True
                elif ch == "'":
                    in_char = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "'":
                in_char = True
            elif ch in "{[(":
                depth += 1
                if ch == "{":
                    seen_brace = True
            elif ch in "}])":
                depth -= 1

        if depth <= 0 and (seen_brace or kind in LINE_DECL_KINDS):
            break
        end_idx += 1

    return min(end_idx, len(lines) - 1)


def parse_top_level_decls(source: str) -> list[dict]:
    """Find declarations that start in column 0 and return their full text and signature."""
    decls = []
    lines = source.splitlines(keepends=True)
    idx = 0
    while idx < len(lines):
        m = TOP_LEVEL_DECL_RE.match(lines[idx])
        if not m:
            idx += 1
            continue

        kind = m.group(3)
        end_idx = scan_decl_end(lines, idx, kind)
        if kind in GROUPING_KINDS:
            idx = end_idx + 1
            continue

        decl_text = "".join(lines[idx : end_idx + 1]).strip()
        sig = decl_text.split("{", 1)[0].strip() if "{" in decl_text else decl_text

        decls.append(
            {
                "kind": kind,
                "name": m.group(4),
                "is_pub": bool(m.group(1)),
                "is_opaque": bool(m.group(2)),
                "signature": sig,
                "text": decl_text,
                "line_count": end_idx - idx + 1,
            }
        )
        idx = end_idx + 1

    return decls


def parse_qdx_sources(repo_root: Path) -> list[dict]:
    examples = []
    compiler_fn_candidates = []

    for d in SOURCE_DIRS:
        base = repo_root / d
        if not base.exists():
            continue
        for qdx_file in sorted(base.rglob("*.qdx")):
            content = qdx_file.read_text(encoding="utf-8").strip()
            if not content:
                continue
            rel_path = qdx_file.relative_to(repo_root).as_posix()
            decls = parse_top_level_decls(content)
            if not decls:
                continue
            file_start = len(examples)

            type_decls = [
                dc["text"]
                for dc in decls
                if dc["kind"]
                in ("record", "union", "const", "trait", "component", "world", "ambient")
            ]
            fn_sigs = [dc["signature"] for dc in decls if dc["kind"] == "fn"]

            ctx_parts = []
            if type_decls:
                types_block = "\n\n".join(type_decls)
                if len(types_block) <= 3000:
                    ctx_parts.append(
                        f"Module declarations in `{rel_path}`:\n```qdx\n{types_block}\n```"
                    )
            if fn_sigs:
                sigs_block = "\n".join(fn_sigs[:40])
                ctx_parts.append(
                    f"Available function signatures in `{rel_path}`:\n```qdx\n{sigs_block}\n```"
                )
            base_context = "\n\n".join(ctx_parts)

            for i, dc in enumerate(decls):
                if dc["kind"] != "fn":
                    continue

                attached_tests = []
                j = i + 1
                while j < len(decls) and decls[j]["kind"] == "test":
                    attached_tests.append(decls[j])
                    j += 1

                if attached_tests and dc["line_count"] <= 60:
                    test_names_desc = ", ".join(
                        f"`{t['name']}` ({t['name'].replace('_', ' ')})"
                        for t in attached_tests
                    )
                    tests_code = "\n\n".join(t["text"] for t in attached_tests)
                    test_prompt_parts = [
                        f"Write qdx `test` block(s) for the function `{dc['name']}` from `{rel_path}`.",
                        f"Test case(s) to cover: {test_names_desc}.",
                    ]
                    if type_decls:
                        tb = "\n\n".join(type_decls)
                        if len(tb) <= 2000:
                            test_prompt_parts.append(
                                f"Relevant types:\n```qdx\n{tb}\n```"
                            )
                    test_prompt_parts.append(
                        f"Function implementation:\n```qdx\n{dc['text']}\n```"
                    )
                    examples.append(
                        make_example(
                            "src_write_test",
                            "\n\n".join(test_prompt_parts),
                            f"```qdx\n{tests_code}\n```",
                        )
                    )

                if not (2 <= dc["line_count"] <= 55):
                    continue
                if len(dc["text"]) < 45 or len(dc["text"]) > 3200:
                    continue

                prompt_parts = [
                    f"Implement the following qdx function in `{rel_path}`:\n```qdx\n{dc['signature']}\n```"
                ]
                if attached_tests:
                    tests_code = "\n\n".join(t["text"] for t in attached_tests)
                    prompt_parts.append(
                        f"It must satisfy these qdx tests:\n```qdx\n{tests_code}\n```"
                    )
                if base_context:
                    prompt_parts.append(base_context)

                ex = make_example(
                    "src_fn_impl",
                    "\n\n".join(prompt_parts),
                    f"```qdx\n{dc['text']}\n```",
                )

                ex["source"] = rel_path
                if d == "compiler":
                    priority = (1 if dc["is_pub"] else 0) + (
                        2 if attached_tests else 0
                    )
                    compiler_fn_candidates.append((priority, rel_path, dc["name"], ex))
                else:
                    examples.append(ex)

            tag_source(examples[file_start:], rel_path)

    rng = random.Random(42)
    rng.shuffle(compiler_fn_candidates)
    compiler_fn_candidates.sort(key=lambda x: x[0], reverse=True)
    for _, _, _, ex in compiler_fn_candidates[:MAX_COMPILER_FN_EXAMPLES]:
        examples.append(ex)

    return examples


def verify_qdx_code(qdx_bin: Path, code: str, expected_stdout: str | None = None, expected_exit: int | None = None):
    """Compile and run a curated qdx program with the real compiler to guarantee 100% accuracy.

    The program is written as `main.qdx` in a fresh workspace and run from there, since
    qdx reads program paths relative to the workspace; `core` is found beside the compiler.
    """
    with tempfile.TemporaryDirectory() as workspace:
        (Path(workspace) / "main.qdx").write_text(code, encoding="utf-8")
        proc = subprocess.run(
            [str(qdx_bin.resolve()), "run", "main.qdx"],
            capture_output=True,
            text=True,
            timeout=60,
            cwd=workspace,
        )
    if proc.stderr:
        raise AssertionError(f"Curated qdx code failed to compile/run:\n{code}\nSTDERR: {proc.stderr}")
    if expected_exit is not None and proc.returncode != expected_exit:
        raise AssertionError(f"Exit mismatch: got {proc.returncode}, expected {expected_exit}\n{code}")
    if expected_stdout is not None and proc.stdout != expected_stdout:
        raise AssertionError(f"Stdout mismatch: got {proc.stdout!r}, expected {expected_stdout!r}\n{code}")


def build_curated_v2_examples(qdx_bin: Path | None) -> list[dict]:
    """
    High-signal, compiler-verified contrastive examples, multi-bug fixes,
    idiomatic coding tasks, and crisp EN/TR Q&A targeting v1 failure modes:
      - No `impl Type { ... }` for inherent methods (top-level `fn name(self: Type, ...)`)
      - `+` is only for numbers; `++` is for bytes/lists with explicit `.to_text()`
      - `and`/`or`/`not` instead of `&&`/`||`/`!`
      - No `.reduce()`/`.filter()`/`.map()` hallucinations; use tail recursion + `match`
      - Do not redefine `core` types (`list[T]`, `maybe[T]`, `result[T, E]`)
      - Accurate module/directory `@path` rules & tail-call stack semantics
    """
    examples: list[dict] = []

    # 1. Compiler-verified bug-fix & contrastive translation examples
    fix_cases = [
        (
            "Fix all compile errors in this qdx program:\n\n"
            "```qdx\nrecord hero { name: bytes, hp: i64 }\n\n"
            "impl hero {\n  fn heal(self: hero, amount: i64) -> hero {\n    self with { hp: self.hp + amount }\n  }\n}\n\n"
            "fn main() -> i64 {\n  let h = hero(name: \"aria\", hp: 40).heal(25);\n  print(h.hp ++ \"\\n\")\n}\n```",
            "Two errors:\n"
            "1. `impl` in qdx is only for traits (`impl trait for type`), never for inherent methods. Define dot-called methods as top-level functions whose first parameter is `self`.\n"
            "2. `++` joins `bytes`, not `i64`. Convert `h.hp` with `.to_text()`.\n\n"
            "Fixed code:\n```qdx\n{code}\n```",
            """record hero { name: bytes, hp: i64 }

fn heal(self: hero, amount: i64) -> hero {
  self with { hp: self.hp + amount }
}

fn main() -> i64 {
  let h = hero(name: "aria", hp: 40).heal(25);
  print(h.hp.to_text() ++ "\\n")
}""",
            "65\n",
            0,
        ),
        (
            "Fix this qdx program so it compiles and prints `26`:\n\n"
            "```qdx\nunion item { coin(value: i64), gem(weight: i64, mult: i64) }\n\n"
            "impl item {\n  fn worth(self) -> i64 {\n    match self {\n      coin(value) => value,\n      gem(weight, mult) => weight * mult,\n    }\n  }\n}\n\n"
            "fn main() -> i64 {\n  print(coin(value: 6).worth() + gem(weight: 4, mult: 5).worth() ++ \"\\n\")\n}\n```",
            "Three errors:\n"
            "1. Remove `impl item { ... }`; define `fn worth(self: item) -> i64` at top level.\n"
            "2. Remove the trailing comma after the last `match` arm.\n"
            "3. Convert the `i64` sum to `bytes` with `.to_text()` before `++`.\n\n"
            "Fixed code:\n```qdx\n{code}\n```",
            """union item { coin(value: i64), gem(weight: i64, mult: i64) }

fn worth(self: item) -> i64 {
  match self {
    coin(value) => value,
    gem(weight, mult) => weight * mult
  }
}

fn main() -> i64 {
  let total = coin(value: 6).worth() + gem(weight: 4, mult: 5).worth();
  print(total.to_text() ++ "\\n")
}""",
            "26\n",
            0,
        ),
        (
            "Why does this qdx code fail to compile, and how do I fix it?\n\n"
            "```qdx\nfn main() -> i64 {\n  let x = 10;\n  if true && x > 5 { print(\"x = \" + x) } else { 0 }\n}\n```",
            "Three errors:\n"
            "1. `&&` is written `and` in qdx (likewise `||` is `or` and `!` is `not`).\n"
            "2. `+` is only for numbers; joining `bytes` uses `++`.\n"
            "3. Numbers do not convert to `bytes` automatically; call `x.to_text()`.\n\n"
            "Fixed code:\n```qdx\n{code}\n```",
            """fn main() -> i64 {
  let x = 10;
  if true and x > 5 { print("x = " ++ x.to_text() ++ "\\n") } else { 0 }
}""",
            "x = 10\n",
            0,
        ),
        (
            "Fix this qdx code that tries to filter and sum a list:\n\n"
            "```qdx\n// sum positive numbers\nfn main() -> i64 {\n  let nums = [-3, 4, -1, 6, 5];\n  let s = nums.filter(|x| x > 0).reduce(0, |a, b| a + b);\n  print(s.to_string() + \"\\n\")\n}\n```",
            "Four errors:\n"
            "1. qdx has no comments (`//` is a syntax error).\n"
            "2. `list[T]` does not have `.filter()` or `.reduce()`; write a tail-recursive function matching `nil()` and `cons(head, tail)`.\n"
            "3. Number-to-bytes conversion is `.to_text()`, not `.to_string()`.\n"
            "4. String/bytes concatenation uses `++`, not `+`.\n\n"
            "Fixed code:\n```qdx\n{code}\n```",
            """fn sum_positive(self: list[i64], acc: i64) -> i64 {
  match self {
    nil() => acc,
    cons(head, tail) =>
      if head > 0 { tail.sum_positive(acc + head) } else { tail.sum_positive(acc) }
  }
}

fn main() -> i64 {
  let nums = [-3, 4, -1, 6, 5];
  print(nums.sum_positive(0).to_text() ++ "\\n")
}""",
            "15\n",
            0,
        ),
        (
            "Fix this qdx program that uses `maybe[i64]`:\n\n"
            "```qdx\nunion maybe[T] { missing(), found(value: T) }\n\n"
            "fn first_positive(self: list[i64]) -> maybe[i64] {\n"
            "  match self {\n    nil() => missing(),\n    cons(head, tail) => if head > 0 { found(value: head) } else { tail.first_positive() }\n  }\n}\n\n"
            "fn main() -> i64 {\n  print([-2, -5, 8, 3].first_positive().unwrap() ++ \"\\n\")\n}\n```",
            "Two issues:\n"
            "1. `maybe[T]` is already built into `core`, so do not redefine it.\n"
            "2. `unwrap()` returns `i64` here; convert it with `.to_text()` (or `match` on `missing()`/`found(value)`) before `++`.\n\n"
            "Fixed code:\n```qdx\n{code}\n```",
            """fn first_positive(self: list[i64]) -> maybe[i64] {
  match self {
    nil() => missing(),
    cons(head, tail) =>
      if head > 0 { found(value: head) } else { tail.first_positive() }
  }
}

fn main() -> i64 {
  match [-2, -5, 8, 3].first_positive() {
    missing() => print("none\\n"),
    found(value) => print(value.to_text() ++ "\\n")
  }
}""",
            "8\n",
            0,
        ),
        (
            "Translate this Python loop into idiomatic qdx:\n\n"
            "```python\ntotal = 0\nfor i in range(1, 11):\n    if i % 2 == 1:\n        total += i\nprint(total)\n```",
            "qdx has no `for` loops or mutable variables; use a tail-recursive function with an accumulator:\n\n```qdx\n{code}\n```",
            """fn sum_odd(current: i64, limit: i64, acc: i64) -> i64 {
  if current > limit { acc }
  else if current % 2 == 1 { sum_odd(current + 1, limit, acc + current) }
  else { sum_odd(current + 1, limit, acc) }
}

fn main() -> i64 {
  print(sum_odd(1, 10, 0).to_text() ++ "\\n")
}""",
            "25\n",
            0,
        ),
        (
            "Write a complete qdx program with `record counter { value: i64, step: i64 }`, a dot-called method `advance(self: counter, times: i64) -> counter` using tail recursion and `with`, and a `main` that starts at `value: 10, step: 3`, advances 4 times, and prints the final value followed by a newline.",
            "```qdx\n{code}\n```",
            """record counter { value: i64, step: i64 }

fn advance(self: counter, times: i64) -> counter {
  if times <= 0 { self }
  else { (self with { value: self.value + self.step }).advance(times - 1) }
}

fn main() -> i64 {
  let c = counter(value: 10, step: 3).advance(4);
  print(c.value.to_text() ++ "\\n")
}""",
            "22\n",
            0,
        ),
        (
            "Write a complete qdx program with `union expr { lit(n: i64), add(left: i64, right: i64), mul(left: i64, right: i64) }`, a dot-called method `eval(self: expr) -> i64`, and a `main` that prints `add(left: 3, right: 4).eval() + mul(left: 5, right: 6).eval()` followed by a newline.",
            "```qdx\n{code}\n```",
            """union expr { lit(n: i64), add(left: i64, right: i64), mul(left: i64, right: i64) }

fn eval(self: expr) -> i64 {
  match self {
    lit(n) => n,
    add(left, right) => left + right,
    mul(left, right) => left * right
  }
}

fn main() -> i64 {
  let res = add(left: 3, right: 4).eval() + mul(left: 5, right: 6).eval();
  print(res.to_text() ++ "\\n")
}""",
            "37\n",
            0,
        ),
        (
            "Write a complete qdx program with a function `min_of(self: list[i64]) -> maybe[i64]` using built-in `maybe[T]` from `core`, and print the minimum of `[9, 3, 14, 5]` followed by a newline.",
            "```qdx\n{code}\n```",
            """fn min_acc(self: list[i64], best: i64) -> i64 {
  match self {
    nil() => best,
    cons(head, tail) =>
      if head < best { tail.min_acc(head) } else { tail.min_acc(best) }
  }
}

fn min_of(self: list[i64]) -> maybe[i64] {
  match self {
    nil() => missing(),
    cons(head, tail) => found(value: tail.min_acc(head))
  }
}

fn main() -> i64 {
  match [9, 3, 14, 5].min_of() {
    missing() => print("empty\\n"),
    found(value) => print(value.to_text() ++ "\\n")
  }
}""",
            "3\n",
            0,
        ),
        (
            "Write a complete qdx program that keeps only numbers greater than 10 from `[4, 15, 8, 23, 11, 2]`, counts them, and prints the count followed by a newline.",
            "```qdx\n{code}\n```",
            """fn above(self: list[i64], limit: i64) -> list[i64] {
  match self {
    nil() => [],
    cons(head, tail) =>
      if head > limit { cons(head: head, tail: tail.above(limit)) }
      else { tail.above(limit) }
  }
}

fn main() -> i64 {
  let kept = [4, 15, 8, 23, 11, 2].above(10);
  print(kept.len().to_text() ++ "\\n")
}""",
            "3\n",
            0,
        ),
    ]

    for prompt, template, code, exp_out, exp_exit in fix_cases:
        if qdx_bin is not None:
            verify_qdx_code(qdx_bin, code, exp_out, exp_exit)
        examples.append(
            make_example("curated_contrastive", prompt, template.replace("{code}", code))
        )

    # 2. High-accuracy EN & TR conceptual Q&A (preventing hallucinations seen in v1)
    qa_pairs = [
        (
            "Why doesn't qdx have loops or comments, and what do you use instead?",
            "qdx intentionally leaves out comments (`//`, `#`, `/* */`) and loop keywords (`for`, `while`).\n\n"
            "- **Instead of comments:** Give values and steps clear names using `const` declarations and small helper functions.\n"
            "- **Instead of loops:** Write a **tail-recursive** function where the loop state is passed in parameters and the recursive call is the very last operation. The compiler compiles tail calls into a loop in constant stack space.\n"
            "- **Important distinction:** Only a tail call (or a tail-recursive `cons(head: ..., tail: recurse(...))` list builder, which qdx optimizes in place) runs in constant stack. A non-tail call such as `1 + f(n - 1)` or branching recursion like `f(n - 1) + f(n - 1)` uses ordinary call stack frames.\n\n"
            "Example:\n```qdx\nfn sum_to(limit: i64, next: i64, total: i64) -> i64 {\n  if next > limit { total } else { sum_to(limit, next + 1, total + next) }\n}\n\nfn main() -> i64 { sum_to(10, 1, 0) }\n```",
        ),
        (
            "How do modules and imports work in qdx? Give a short example.",
            "qdx has **no `import` statements**. Every **directory** is a module:\n\n"
            "- All `.qdx` files inside the **same directory** share their declarations directly with **no `@` address** needed.\n"
            "- A bare name is looked up in the file's own directory, then in `core` (such as `list[T]`, `maybe[T]`, `result[T, E]`, `len`, `to_text`), then in the root of `std` (the files directly in `std/`). The first place that declares it wins.\n"
            "- To reference a `pub` declaration from **another directory**, write `name@dir` or `name@dir/subdir` (the path is always a **directory** path written from the workspace, never a file name), as in `read_file@std/io(path)`.\n"
            "- `core` names are always written bare; `hasher@core` is refused.\n\n"
            "Example (`math/calc.qdx` and `app/main.qdx`):\n\n"
            "File: `math/calc.qdx`\n```qdx\npub fn square(n: i64) -> i64 { n * n }\n```\n\n"
            "File: `app/main.qdx`\n```qdx\nfn main() -> i64 { square@math(7) }\n```",
        ),
        (
            "How do dot-called methods and `impl` blocks work in qdx?",
            "In qdx, **dot-called methods are regular top-level functions** whose first parameter is named `self`:\n\n"
            "```qdx\nrecord box { w: i64, h: i64 }\n\nfn area(self: box) -> i64 { self.w * self.h }\n```\n\n"
            "You call it as `box(w: 3, h: 4).area()`.\n\n"
            "Unlike Rust, **qdx never uses `impl Type { ... }` for inherent methods**. `impl` is used **only** to implement a `trait` for a type, e.g. `impl shown for box { ... }`.",
        ),
        (
            "What are the operator rules for `+`, `++`, and booleans in qdx?",
            "- **`+`, `-`, `*`, `/`, `%`:** Only work on numbers of the **same** integer type (e.g. two `i64`s). Never mix types or use `+` on `bytes`.\n"
            "- **`++`:** Concatenates two `bytes` values or two `list[T]` values. To include a number in `bytes`, convert it explicitly with `.to_text()` (there is no `.to_string()` or string interpolation).\n"
            "- **Booleans:** Written as words — `and`, `or`, `not` (never `&&`, `||`, or `!`).",
        ),
        (
            "QDX dilinde metotlar nasıl tanımlanır? Rust'taki gibi `impl` bloğu var mı?",
            "Hayır — QDX'te `impl` bloğu **sadece trait implementasyonu** (`impl trait_adi for tip`) içindir, Rust'taki gibi `impl Tip { ... }` yazılmaz.\n\n"
            "Nokta ile çağrılan metotlar, ilk parametresi `self` olan normal top-level fonksiyonlar olarak tanımlanır:\n\n"
            "```qdx\nrecord dikdortgen { en: i64, boy: i64 }\n\nfn alan(self: dikdortgen) -> i64 { self.en * self.boy }\n\nfn main() -> i64 {\n  let d = dikdortgen(en: 4, boy: 5);\n  print(d.alan().to_text() ++ \"\\n\")\n}\n```",
        ),
        (
            "QDX dilinde döngü ve yorum satırı neden yok, bunların yerine ne kullanılır?",
            "QDX'te `for`/`while` döngüleri ve yorum satırları (`//`, `#`, `/* */`) bilinçli olarak yoktur:\n\n"
            "- **Yorum satırı yerine:** Anlamlı `const` sabitleri ve küçük yardımcı fonksiyon isimleri kullanılır.\n"
            "- **Döngü yerine:** Kuyruk özyinelemesi (**tail recursion**) kullanılır. Değişen durum parametre olarak taşınır ve özyinelemeli çağrı fonksiyonun son ifadesi olursa derleyici bunu sabit stack kullanan bir döngüye çevirir.\n\n"
            "```qdx\nfn topla(n: i64, acc: i64) -> i64 {\n  if n == 0 { acc } else { topla(n - 1, acc + n) }\n}\n\nfn main() -> i64 { topla(10, 0) }\n```",
        ),
        (
            "QDX dilinde modüller ve dosyalar arası erişim nasıl çalışır?",
            "QDX'te `import` anahtar kelimesi yoktur; her **klasör** bir modüldür:\n\n"
            "- **Aynı klasördeki** tüm `.qdx` dosyaları birbirinin tanımlarını doğrudan görür (`@` gerekmez).\n"
            "- Adressiz (çıplak) bir isim önce dosyanın kendi klasöründe, sonra `core` içinde (`list[T]`, `maybe[T]`, `result[T, E]`), en son da `std` kökündeki (doğrudan `std/` altındaki) dosyalarda aranır; ilk bulunan kazanır.\n"
            "- `core` isimleri her zaman adressiz yazılır; `hasher@core` reddedilir.\n"
            "- **Başka bir klasördeki** `pub` bir tanıma erişmek için dosya adı değil **klasör yolu** ile `isim@klasor` veya `isim@ust/alt` yazılır (ör. `step@engine/physics`).",
        ),
    ]

    for q, a in qa_pairs:
        examples.append(make_example("curated_qa", q, a))

    return examples


def validate_and_filter(examples: list[dict]) -> tuple[list[dict], dict]:
    seen = set()
    clean = []
    dropped = {"duplicate": 0, "too_long": 0, "empty": 0, "hugo_leak": 0}

    for ex in examples:
        u = ex["messages"][1]["content"]
        a = ex["messages"][2]["content"]
        total_len = sum(len(m["content"]) for m in ex["messages"])

        if not u or not a:
            dropped["empty"] += 1
            continue
        if total_len > MAX_TOTAL_CHARS:
            dropped["too_long"] += 1
            continue
        if "{{<" in u or "{{<" in a or "{{%" in u or "{{%" in a:
            dropped["hugo_leak"] += 1
            continue

        key = u
        if key in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(key)
        clean.append(ex)

    return clean, dropped


QDX_REPO = "https://github.com/qdx-lang/qdx.git"


def build_dataset(root: Path, out_dir: Path, verify: bool = True, qdx_rev: str = ""):
    qdx_bin = root / "bootstrap" / "qdx" if verify else None
    if qdx_bin is not None and not qdx_bin.exists():
        qdx_bin = None

    all_examples: list[dict] = []
    source_counts: dict[str, int] = {}

    docs_dir = root / "docs" / "content"
    if docs_dir.exists():
        doc_examples = parse_docs_dir(docs_dir)
        source_counts["docs/content"] = len(doc_examples)
        all_examples.extend(doc_examples)

    cases_dir = root / "tasks" / "cases"
    if cases_dir.exists():
        libraries = load_case_libraries(cases_dir)
        case_examples: list[dict] = []
        for case_file in sorted(cases_dir.rglob("*.case")):
            if "libraries" in case_file.relative_to(cases_dir).parts:
                continue
            rel_name = case_file.relative_to(cases_dir).with_suffix("").as_posix()
            case_examples.extend(
                tag_source(
                    parse_case_file(
                        case_file.read_text(encoding="utf-8"), rel_name, libraries
                    ),
                    f"tasks/cases/{rel_name}.case",
                )
            )
        source_counts["tasks/cases"] = len(case_examples)
        all_examples.extend(case_examples)

    empty_sources = [name for name, count in source_counts.items() if count == 0]
    if empty_sources:
        raise SystemExit(
            f"No examples were extracted from {', '.join(empty_sources)} in {root}; "
            "the qdx repo layout has probably changed and build_dataset.py needs updating."
        )

    all_examples.extend(parse_qdx_sources(root))
    all_examples.extend(tag_source(build_curated_v2_examples(qdx_bin), "curated"))

    clean_examples, dropped = validate_and_filter(all_examples)

    rng = random.Random(42)
    rng.shuffle(clean_examples)

    write_outputs(clean_examples, out_dir, qdx_rev or git_rev(root))
    print("Dropped:", dropped)


def git_rev(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True
        )
    except OSError:
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def split_of(source: str) -> str:
    """Assign whole source files to one split, so near-identical examples never cross it."""
    if source == "curated":
        return "train"
    bucket = int(hashlib.sha256(source.encode("utf-8")).hexdigest(), 16) % 100
    return "validation" if bucket < VALIDATION_PERCENT else "train"


def write_jsonl(path: Path, examples: list[dict]):
    with path.open("w", encoding="utf-8") as f:
        for ex in examples:
            row = {
                "messages": ex["messages"],
                "category": ex["category"],
                "source": ex["source"],
            }
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def dataset_card(counts: dict[str, dict[str, int]], qdx_rev: str) -> str:
    total = {split: sum(c[split] for c in counts.values()) for split in SPLITS}
    rows = "\n".join(
        f"| `{cat}` | {c['train']} | {c['validation']} |"
        for cat, c in sorted(counts.items())
    )
    rev_line = (
        f"Built from qdx commit [`{qdx_rev[:12]}`](https://github.com/qdx-lang/qdx/commit/{qdx_rev})."
        if qdx_rev
        else "Built from qdx `main`."
    )
    return f"""---
pretty_name: qdx SFT
language:
- en
- tr
task_categories:
- text-generation
tags:
- code
- qdx
- sft
configs:
- config_name: default
  data_files:
  - split: train
    path: train.jsonl
  - split: validation
    path: validation.jsonl
---

# qdx SFT

Chat-format fine-tuning examples for the [qdx](https://github.com/qdx-lang/qdx) programming language,
generated by [qdx-dataset](https://github.com/qdx-lang/qdx-dataset) from the qdx documentation,
test cases and source code. {rev_line}

Every expected output comes from the qdx repository, where the documentation examples and test
cases are compiled and run on each build.

## Format

Each line is one example:

- `messages`: a system, a user and an assistant message
- `category`: what kind of task the example is
- `source`: the path in the qdx repository it was made from (`curated` for hand-written ones)

```python
from datasets import load_dataset

ds = load_dataset("qdx-lang/qdx-sft")
```

The validation split holds whole source files (about {VALIDATION_PERCENT}%), so no file contributes to both splits.
`qdx_dataset.jsonl` holds both splits together.

## Categories

| category | train | validation |
| --- | ---: | ---: |
{rows}
| **total** | **{total['train']}** | **{total['validation']}** |
"""


def write_outputs(examples: list[dict], out_dir: Path, qdx_rev: str):
    out_dir.mkdir(parents=True, exist_ok=True)
    by_split: dict[str, list[dict]] = {split: [] for split in SPLITS}
    counts: dict[str, dict[str, int]] = {}
    for ex in examples:
        split = split_of(ex["source"])
        by_split[split].append(ex)
        counts.setdefault(ex["category"], {s: 0 for s in SPLITS})[split] += 1

    write_jsonl(out_dir / "qdx_dataset.jsonl", examples)
    for split, rows in by_split.items():
        write_jsonl(out_dir / f"{split}.jsonl", rows)
    (out_dir / "README.md").write_text(dataset_card(counts, qdx_rev), encoding="utf-8")

    print(
        f"Wrote {len(examples)} examples to {out_dir} "
        f"({len(by_split['train'])} train, {len(by_split['validation'])} validation)"
    )
    print("Category breakdown (train / validation):")
    for cat, c in sorted(counts.items()):
        print(f"  {cat:22s}: {c['train']:5d} / {c['validation']}")


def main():
    parser = argparse.ArgumentParser(
        description="Build the qdx training dataset from the public qdx repo."
    )
    parser.add_argument(
        "--ref", default="main", help="qdx branch or tag to build from (default: main)"
    )
    parser.add_argument(
        "--qdx", type=Path, help="use an existing qdx checkout instead of cloning"
    )
    parser.add_argument(
        "--qdx-rev",
        default="",
        help="qdx commit to name in the dataset card (default: read from the checkout)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("dist"),
        help="directory for qdx_dataset.jsonl, train.jsonl, validation.jsonl and README.md (default: dist)",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="skip compiling and running the curated examples with bootstrap/qdx",
    )
    args = parser.parse_args()
    verify = not args.no_verify

    if args.qdx is not None:
        build_dataset(args.qdx, args.out_dir, verify, args.qdx_rev)
        return

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "qdx"
        subprocess.run(
            ["git", "clone", "--depth", "1", "--branch", args.ref, QDX_REPO, str(root)],
            check=True,
        )
        build_dataset(root, args.out_dir, verify, args.qdx_rev)


if __name__ == "__main__":
    main()
