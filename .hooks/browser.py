"""One browser command for agents: plain steps, sign-in per role and full-page captures."""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import cast

from gate_config import GateConfig, parse_config

TOOL = "agent-browser"
INIT_SCRIPTS = "AGENT_BROWSER_INIT_SCRIPTS"
ROUTE_FLAG = "--init-script"
RELAUNCH = re.compile(r"init-scripts: (?!default )\S.*relaunched browser")
IDLE_LIMIT = "AGENT_BROWSER_IDLE_TIMEOUT_MS"
IDLE_MS = "300000"
MAX_SESSIONS = 4
ROLE_NAME = re.compile(r"[A-Za-z0-9_-]+")
USAGE = (
    "browser --session S <agent-browser step>: run one step from .hard-eng/browser. "
    "browser capture <url> --session S [--state FILE] [--ring SELECTOR] [--name NAME]: "
    "whole-page images at the standard widths with red boxes and hidden emails and phones, "
    "and a measured record for each image. "
    "browser measure --session S --name NAME [--ring SELECTOR]: the same for the open "
    "session's page at its current width. "
    "browser signin <role> --session S: save a session file for a role of hard-eng.gates.json. "
    "Every step needs its own --session; close --all is refused."
)
TIMEOUT = 600
STEP_TIMEOUT = 300
REFRESH_SECONDS = 24 * 60 * 60
WIDTHS = (390, 768, 1280)
READABLE_KINDS = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
SHARED = (
    "Each agent keeps its own browser session: pass --session NAME, and never "
    "`close --all`, because parallel agents share the tool."
)
USERNS_LIMIT = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
CHROME_PROFILE = Path("/etc/apparmor.d/agent-browser-chrome")
PROFILE = (
    "abi <abi/4.0>,\\ninclude <tunables/global>\\nprofile agent-browser-chrome "
    "@{HOME}/.agent-browser/browsers/chrome-*/chrome flags=(unconfined) {\\n  userns,\\n}\\n"
)
NO_SANDBOX = re.compile(r"(?:^|[\s,])--no-sandbox(?=$|[\s,=])")
SESSION_NAME = re.compile(r"[\w-]+")
INPUT_VERBS = frozenset(
    {
        "click",
        "dblclick",
        "type",
        "fill",
        "press",
        "tap",
        "key",
        "keydown",
        "keyup",
        "check",
        "uncheck",
        "select",
        "drag",
        "upload",
        "download",
    }
)
KEYBOARD_INPUT = frozenset({"type", "inserttext"})
MOUSE_INPUT = frozenset({"down", "up"})
FIND_LOCATORS = frozenset(
    {"role", "text", "label", "placeholder", "alt", "title", "testid", "first", "last"}
)
MAX_ACTIONS = 500
MAX_NOTED_STEPS = 8
PLAIN_FLAGS = frozenset({"--json", "--headed", "--debug", "--annotate"})

EMAIL = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
HIDE_JS = r"""const phone = /(?<!\d)(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,5}\)|\d{2,5})[\s.-]?\d{3,5}(?:[\s.-]?\d{3,5})?(?!\d)/g;
const hide = (text) => text
  .replace(/EMAIL/g, "[hidden]")
  .replace(phone, (found) => (found.replace(/\D/g, "").length >= 9 ? "[hidden]" : found));
""".replace("EMAIL", EMAIL)
PAGE_SCRIPT = (
    "(async () => {\n"
    + HIDE_JS
    + """const hideText = (node) => {
  if (node.parentElement?.closest("script,style,noscript")) return;
  const text = hide(node.nodeValue);
  if (text !== node.nodeValue) node.nodeValue = text;
};
const replaceFrame = (frame) => {
  if (!frame.isConnected) return;
  const box = frame.getBoundingClientRect();
  const holder = frame.ownerDocument.createElement("div");
  for (const name of ["id", "class", "style"]) {
    const value = frame.getAttribute(name);
    if (value !== null) holder.setAttribute(name, value);
  }
  holder.dataset.hardEngFrame = "";
  holder.textContent = "[frame hidden]";
  Object.assign(holder.style, {
    boxSizing: "border-box", overflow: "hidden", background: "#888", color: "#fff", font: "12px sans-serif",
  });
  if (box.width && box.height) Object.assign(holder.style, { width: box.width + "px", height: box.height + "px" });
  frame.replaceWith(holder);
};
const observer = new MutationObserver((changes) => {
  for (const change of changes) {
    if (change.type === "characterData") hideText(change.target);
    else if (change.type === "attributes" && change.target.matches("iframe,frame")) replaceFrame(change.target);
    else change.addedNodes.forEach(hideAll);
  }
});
const watch = (root) => {
  hideAll(root);
  observer.observe(root, {
    subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["src", "srcdoc"],
  });
};
const wrap = (view) => {
  const attach = view.Element.prototype.attachShadow;
  if (attach.hardEngWrapped) return;
  const wrapped = function (init) {
    const root = attach.call(this, init);
    watch(root);
    return root;
  };
  wrapped.hardEngWrapped = true;
  view.Element.prototype.attachShadow = wrapped;
};
wrap(window);
const watchFrame = (frame) => {
  let inner = null;
  try { inner = frame.contentDocument; } catch (error) { inner = null; }
  if (!inner?.body || !READABLE.includes(inner.contentType) || (inner.URL === "about:blank" && frame.getAttribute("src"))) return replaceFrame(frame);
  frame.dataset.hardEngRead = "";
  wrap(inner.defaultView);
  if (!frame.hardEngWatched) {
    frame.hardEngWatched = true;
    frame.addEventListener("load", () => watchFrame(frame));
  }
  watch(inner.body);
};
const hideAll = (root) => {
  if (root.nodeType === Node.TEXT_NODE) return hideText(root);
  if (root.nodeType !== Node.ELEMENT_NODE && root.nodeType !== Node.DOCUMENT_FRAGMENT_NODE) return;
  const walker = (root.ownerDocument || document).createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) hideText(node);
  for (const element of [root, ...root.querySelectorAll("*")]) {
    if (element.matches?.("input,textarea") && element.type !== "password") element.value = hide(element.value);
    if (element.shadowRoot) watch(element.shadowRoot);
    if (element.matches?.("iframe,frame")) watchFrame(element);
    else if (element.matches?.("object,embed")) replaceFrame(element);
  }
};
watch(document.body);
window.hardEngMasked = true;
const pageHeight = document.documentElement.scrollHeight;
const fixed = [...document.body.querySelectorAll("*")].flatMap((element) => {
  const style = getComputedStyle(element);
  const box = element.getBoundingClientRect();
  const inside = box.left >= -1 && box.top >= -1 && box.right <= innerWidth + 1 && box.bottom <= innerHeight + 1;
  return style.position === "fixed" && box.width && box.height && inside ? [{ element, style, box }] : [];
});
for (const { element, style, box } of fixed) {
  const atBottom = style.top === "auto" || box.top + box.height / 2 > innerHeight / 2;
  Object.assign(element.style, {
    position: "absolute", top: "0px", left: "0px", bottom: "auto", right: "auto",
    width: box.width + "px", height: box.height + "px", boxSizing: "border-box",
  });
  const now = element.getBoundingClientRect();
  element.style.top = (atBottom ? pageHeight - innerHeight : 0) + box.top - now.top - scrollY + "px";
  element.style.left = box.left - now.left + "px";
}
document.querySelectorAll("[data-he-ring]").forEach((ring) => ring.remove());
const missing = [];
const boxes = [];
for (const selector of RINGS) {
  let found = [];
  try { found = [...document.querySelectorAll(selector)]; } catch (error) { found = []; }
  const shown = found.filter((element) => {
    const box = element.getBoundingClientRect();
    return box.width > 0 && box.height > 0;
  });
  if (!shown.length) missing.push(selector);
  for (const element of shown) {
    const box = element.getBoundingClientRect();
    boxes.push({
      x: Math.round(box.left + scrollX),
      y: Math.round(box.top + scrollY),
      w: Math.round(box.width),
      h: Math.round(box.height),
    });
    const ring = document.createElement("div");
    ring.dataset.heRing = "";
    Object.assign(ring.style, {
      position: "absolute", left: box.left + scrollX + "px", top: box.top + scrollY + "px",
      width: box.width + "px", height: box.height + "px", boxSizing: "border-box",
      border: "3px solid red", pointerEvents: "none", zIndex: "2147483647",
    });
    document.documentElement.appendChild(ring);
  }
}
return JSON.stringify({ missing, boxes });
})()""".replace("READABLE", json.dumps(sorted(READABLE_KINDS)))
)


FRAME_CHECK = """(() => {
const unread = (root) => [...root.querySelectorAll("*")].reduce((count, element) => {
  if (element.matches("object,embed")) return count + 1;
  if (element.shadowRoot) count += unread(element.shadowRoot);
  if (!element.matches("iframe,frame")) return count;
  if (!("hardEngRead" in element.dataset)) return count + 1;
  try {
    const inner = element.contentDocument;
    return READABLE.includes(inner.contentType) ? count + unread(inner) : count + 1;
  } catch (error) { return count + 1; }
}, 0);
return unread(document);
})()""".replace("READABLE", json.dumps(sorted(READABLE_KINDS)))


DOCUMENT_STATE = "[document.contentType, window.hardEngMasked === true]"


def browser_roles(config: GateConfig) -> dict[str, dict[str, str]]:
    """Each `browser.roles` entry: a login page and the names of the variables that hold its sign-in."""
    section = config.get("browser", {})
    roles = section.get("roles", {}) if isinstance(section, dict) else None
    if not isinstance(roles, dict):
        raise TypeError("browser must be an object whose roles is an object")
    required = {"url", "username_env", "password_env"}
    for name, role in roles.items():
        if (
            not ROLE_NAME.fullmatch(name)
            or not isinstance(role, dict)
            or not required <= role.keys() <= required | {"env_file"}
            or not all(isinstance(value, str) and value for value in role.values())
        ):
            raise TypeError(
                f"browser.roles.{name} needs url, username_env and password_env as text, "
                "and may have env_file; the role name uses letters, digits, - and _"
            )
    return cast(dict[str, dict[str, str]], roles)


def output_folder(root: Path) -> Path:
    folder = root / ".hard-eng/browser"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def ensure_tool() -> str:
    """Install agent-browser when missing, else reuse it offline; look for a newer release once a day."""
    import fcntl
    from contextlib import redirect_stdout

    from tool_setup import PACKAGES, provision_batch, shared_tool_folder

    stamp = shared_tool_folder() / "browser-refreshed"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    lock = (stamp.parent / "browser-install.lock").open("a")
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with redirect_stdout(sys.stderr):
            due = (
                not stamp.exists()
                or time.time() - stamp.stat().st_mtime > REFRESH_SECONDS
            )
            batch = [PACKAGES[TOOL] + "@latest"]
            try:
                provision_batch(batch, TIMEOUT, offline=not due)
            except (subprocess.SubprocessError, OSError, ValueError):
                if not due:
                    raise
                provision_batch(batch, TIMEOUT, offline=True)
                due = False
            tool = shutil.which(TOOL)
            if tool is None:
                raise ValueError(f"{TOOL} is not on PATH after its install")
            digest = hashlib.sha256(tool.encode()).hexdigest()[:12]
            chrome = stamp.parent / f"browser-chrome-{digest}"
            if due or not chrome.is_file():
                done = subprocess.run(
                    [tool, "install"],
                    stdout=subprocess.PIPE,
                    text=True,
                    check=False,
                    timeout=TIMEOUT,
                )
                print(done.stdout, end="")
                if done.returncode:
                    raise ValueError(f"`{TOOL} install` failed; its messages are above")
                chrome.touch()
                if due:
                    stamp.touch()
    return tool


def sandbox_refusal(steps: list[str]) -> str | None:
    if any(
        NO_SANDBOX.search(text)
        for text in [*steps, os.environ.get("AGENT_BROWSER_ARGS", "")]
    ):
        return (
            "browser: --no-sandbox is refused, because it lets a page reach this "
            "machine and the signed-in session files."
        )
    if (
        USERNS_LIMIT.is_file()
        and USERNS_LIMIT.read_text().strip() == "1"
        and not CHROME_PROFILE.is_file()
    ):
        return (
            "browser: this Linux limits user namespaces through AppArmor, so Chrome "
            "cannot start its sandbox. Never pass --no-sandbox. Ask the user to run "
            f"once, as root:\n{root_step()}"
        )
    return None


def root_step() -> str:
    """The one-time step that lets the downloaded Chrome keep its sandbox under AppArmor."""
    return (
        f"printf '{PROFILE}' | sudo tee {CHROME_PROFILE} >/dev/null"
        f" && sudo apparmor_parser -r {CHROME_PROFILE}"
    )


def refusal(steps: list[str]) -> str | None:
    if not any(step == "--session" or step.startswith("--session=") for step in steps):
        return "browser: pass --session NAME. " + SHARED
    if "close" in steps and "--all" in steps:
        return "browser: `close --all` would end other agents' browsers. " + SHARED
    return None


def session_step(argv: list[str]) -> tuple[str, list[str]] | None:
    """The session and the step words of `--session S <step>`; nothing for any other form."""
    if argv[:1] == ["--session"]:
        session, steps = (argv[1] if len(argv) > 1 else ""), argv[2:]
    elif argv and argv[0].startswith("--session="):
        session, steps = argv[0].removeprefix("--session="), argv[1:]
    else:
        return None
    return (session, steps) if SESSION_NAME.fullmatch(session) else None


def pointer_mark(argv: list[str]) -> tuple[str, bool] | None:
    """The session and whether the pointer stays on the page after a step: a hover or a mouse move keeps it, a click, a tap, a drag, a mouse button or a new page moves it away; any other step leaves it as it was."""
    if (
        found := session_step([item for item in argv if item not in PLAIN_FLAGS])
    ) is None:
        return None
    session, steps = found
    verb = steps
    if steps[:1] == ["find"]:
        verb = steps[4:] if steps[1:2] == ["nth"] else steps[3:]
    match verb:
        case ["hover", *_] | ["mouse", "move", *_]:
            return session, True
        case [("click" | "dblclick" | "tap" | "drag" | "open"), *_]:
            return session, False
        case ["mouse", ("down" | "up"), *_]:
            return session, False
    return None


def action_mark(argv: list[str]) -> tuple[str, str] | None:
    """The session and the verb of a step that commits input, read from `--session S <step>` only."""
    if (found := session_step(argv)) is None:
        return None
    session, steps = found
    match steps:
        case [verb, *_] if verb in INPUT_VERBS:
            return session, verb
        case ["keyboard", kind, *_] if kind in KEYBOARD_INPUT:
            return session, f"keyboard {kind}"
        case ["mouse", kind, *_] if kind in MOUSE_INPUT:
            return session, f"mouse {kind}"
        case ["find", locator, _, verb, *_] if (
            locator in FIND_LOCATORS and verb in INPUT_VERBS
        ):
            return session, f"find {verb}"
        case ["find", "nth", _, _, verb, *_] if verb in INPUT_VERBS:
            return session, f"find {verb}"
    return None


def actions_file(folder: Path, session: str) -> Path:
    return folder / f"actions-{session}.log"


def record_action(folder: Path, argv: list[str]) -> None:
    """Note the time of a step that commits input; the page cannot write this file, and a failure here never touches the step."""
    mark = action_mark(argv)
    if mark is None:
        return
    try:
        with actions_file(folder, mark[0]).open("a") as handle:
            handle.write(f"{time.time_ns() // 1_000_000} {mark[1]}\n")
    except OSError:
        return


def pointer_file(folder: Path, session: str) -> Path:
    return folder / f"pointer-{session}.txt"


def record_pointer(folder: Path, argv: list[str]) -> None:
    """Note whether the last pointer step of the session left the pointer on the page; a failure here never touches the step."""
    mark = pointer_mark(argv)
    if mark is None:
        return
    try:
        pointer_file(folder, mark[0]).write_text("held\n" if mark[1] else "moved\n")
    except OSError:
        return


def forget_session(folder: Path, session: str) -> None:
    """Drop what a closed or unopened session left: its init scripts and its pointer note."""
    route_file(folder, session).unlink(missing_ok=True)
    pointer_file(folder, session).unlink(missing_ok=True)


def pointer_held(folder: Path, session: str) -> bool:
    """Whether the last hover or mouse move of the session still holds the pointer on the page."""
    if not SESSION_NAME.fullmatch(session):
        return False
    try:
        return pointer_file(folder, session).read_text() == "held\n"
    except OSError:
        return False


def session_actions(folder: Path, session: str) -> list[tuple[int, str]]:
    """Each recorded action of a session as (time in ms since 1970, verb); lines that do not read are skipped."""
    if not SESSION_NAME.fullmatch(session):
        return []
    try:
        lines = actions_file(folder, session).read_text().splitlines()
    except OSError:
        return []
    found: list[tuple[int, str]] = []
    for line in lines[-MAX_ACTIONS:]:
        stamp, _, verb = line.partition(" ")
        if stamp.isdigit() and verb:
            found.append((int(stamp), verb))
    return found


def hold_script_file() -> str | None:
    """The file of the script that makes every request of a page wait the same time; it sits in the shared tool folder, named by its text, so no checkout changes."""
    from tool_setup import shared_tool_folder
    from ui_measure import hold_script

    text = hold_script()
    path = (
        shared_tool_folder()
        / f"request-hold-{hashlib.sha256(text.encode()).hexdigest()[:12]}.js"
    )
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        partial.write_text(text)
        partial.replace(path)
    return str(path)


def route_file(folder: Path, session: str) -> Path:
    return folder / f"init-scripts-{session}.txt"


def route_scripts(folder: Path, session: str) -> list[str]:
    """The init scripts that the steps of this session named with `--init-script`; the browser tool keeps one set for a session and starts the page again when a later step names another set, so each step gets all of them."""
    if not SESSION_NAME.fullmatch(session):
        return []
    try:
        return route_file(folder, session).read_text().splitlines()
    except OSError:
        return []


def split_route_scripts(steps: list[str]) -> tuple[list[str], list[str]]:
    """The steps without their `--init-script` flags, and the script files that those flags named."""
    kept: list[str] = []
    files: list[str] = []
    steps_iter = iter(steps)
    for step in steps_iter:
        if step == ROUTE_FLAG:
            files.append(next(steps_iter, ""))
        elif step.startswith(f"{ROUTE_FLAG}="):
            files.append(step.removeprefix(f"{ROUTE_FLAG}="))
        else:
            kept.append(step)
    return kept, files


def keep_route_scripts(folder: Path, session: str, files: list[str]) -> None:
    """Save the init scripts of a session's route, as full paths, so every later step of the session runs them with the request delay."""
    missing = [name for name in files if not name or not Path(name).is_file()]
    if missing:
        raise ValueError(
            f"the init script {missing[0] or '(no file named)'} cannot run: it is not a file. "
            "Name an existing file after --init-script"
        )
    if not SESSION_NAME.fullmatch(session):
        raise ValueError("--init-script needs a valid --session name")
    saved = dict.fromkeys(
        [
            *route_scripts(folder, session),
            *(str(Path(name).resolve()) for name in files),
        ]
    )
    route_file(folder, session).write_text("\n".join(saved) + "\n")


def checkout_space(folder: Path, session: str = "") -> dict[str, str]:
    """Sessions live in the home folder; a namespace per checkout keeps worktrees apart, an idle session shuts itself down after a fixed time, and each page starts with the same request delay, beside the init scripts that the user's environment and the session's route name."""
    digest = hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:10]
    env = {
        **os.environ,
        "AGENT_BROWSER_NAMESPACE": "he-" + digest,
        IDLE_LIMIT: IDLE_MS,
    }
    scripts = [
        env.get(INIT_SCRIPTS),
        *route_scripts(folder, session),
        hold_script_file(),
    ]
    env[INIT_SCRIPTS] = ",".join(dict.fromkeys(script for script in scripts if script))
    return env


def step_session(steps: list[str]) -> str:
    for index, step in enumerate(steps):
        if step == "--session":
            return steps[index + 1] if index + 1 < len(steps) else ""
        if step.startswith("--session="):
            return step.removeprefix("--session=")
    return ""


def step_verb(steps: list[str]) -> str:
    """The first word of a step after its `--session NAME` flag."""
    rest = list(steps)
    while rest and (rest[0].startswith("--session=") or rest[0] == "--session"):
        rest = rest[2:] if rest[0] == "--session" else rest[1:]
    return rest[0] if rest else ""


def limit_sessions(tool: str, folder: Path, session: str) -> None:
    """Refuse a session name that is not open yet when this checkout already holds the most it may, so a job that never closes cannot pile up browsers."""
    done = subprocess.run(
        [tool, "session", "list", "--json"],
        cwd=folder,
        env=checkout_space(folder, session),
        capture_output=True,
        text=True,
        check=False,
        timeout=STEP_TIMEOUT,
    )
    try:
        payload = json.loads(done.stdout)
        open_names = [
            str(name) for name in (payload.get("data") or payload)["sessions"]
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    if session not in open_names and SESSION_NAME.fullmatch(session):
        forget_session(folder, session)
    if session in open_names or len(open_names) < MAX_SESSIONS:
        return
    closers = "; ".join(
        f"python3 .hooks/hard-eng.py browser --session {name} close"
        for name in open_names
    )
    raise ValueError(
        f"this checkout holds {len(open_names)} open browser sessions ({', '.join(open_names)}), "
        f"the most it may hold, and {session} is a new one. Close one first: {closers}"
    )


def run_tool(
    tool: str, folder: Path, session: str, *arguments: str, text: str | None = None
) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(
        [tool, "--session", session, *arguments],
        cwd=folder,
        env=checkout_space(folder, session),
        input=text,
        capture_output=True,
        text=True,
        check=False,
        timeout=STEP_TIMEOUT,
    )
    if arguments[:1] == ("close",) and SESSION_NAME.fullmatch(session):
        forget_session(folder, session)
    return done


def require(result: subprocess.CompletedProcess[str], secret: str = "") -> str:
    if result.returncode:
        message = (result.stderr or result.stdout).strip()
        raise ValueError(
            f"{TOOL} failed: {message.replace(secret, '***') if secret else message}"
        )
    if RELAUNCH.search(result.stderr):
        raise ValueError(
            f"{TOOL} started the page again because the init scripts of this step differ from the steps before it, "
            "so the page state is gone and no image was kept. Close the session and open the page again "
            f"with `browser --session NAME open --init-script <file> <url>`: {result.stderr.strip()}"
        )
    return result.stdout


def unread_frames(tool: str, folder: Path, session: str, width: int) -> None:
    if json.loads(require(run_tool(tool, folder, session, "eval", FRAME_CHECK))):
        raise ValueError(
            f"a frame or embed that the capture could not read was on the page at width {width}, "
            "so it could show personal data; no image was kept"
        )


def require_readable_document(
    tool: str, folder: Path, session: str, masked: bool = False
) -> None:
    """Refuse a document that the page script cannot read and mask; the browser reports its kind. With `masked`, also refuse a document that is not the one the page script hid personal data in."""
    kind, hidden = json.loads(
        require(run_tool(tool, folder, session, "eval", DOCUMENT_STATE))
    )
    if kind not in READABLE_KINDS:
        raise ValueError(
            f"the document is {kind}, which capture cannot read to hide emails and phones, "
            "so no image was kept"
        )
    if masked and not hidden:
        raise ValueError(
            "the page changed to another document after its emails and phones were hidden, "
            "so no image was kept"
        )


def eval_flags(tool: str, folder: Path, session: str, script: str) -> list[bool]:
    """The list of true and false values that a script run in the open page returns."""
    reply = require(run_tool(tool, folder, session, "eval", "--stdin", text=script))
    return cast(list[bool], json.loads(json.loads(reply)))


def axe_on_screen(tool: str, folder: Path, session: str) -> list[dict[str, object]]:
    """The axe violations on elements the page shows: none behind a modal and no contrast finding on decoration."""
    from ui_measure import AXE_TAGS, axe_findings, behind_script, decoration_script

    audit = require(
        run_tool(tool, folder, session, "a11y", "--tags", AXE_TAGS, "--json")
    )
    axe = axe_findings(audit)
    if axe:
        gone = eval_flags(
            tool, folder, session, behind_script([str(item["at"]) for item in axe])
        )
        axe = [item for item, flag in zip(axe, gone, strict=True) if not flag]
    contrast = [item for item in axe if item["rule"] == "contrast"]
    if contrast:
        flags = eval_flags(
            tool,
            folder,
            session,
            decoration_script([str(item["at"]) for item in contrast]),
        )
        skipped = [item for item, flag in zip(contrast, flags, strict=True) if flag]
        axe = [item for item in axe if not any(item is gone for gone in skipped)]
    return axe


def measure_page(
    tool: str, folder: Path, session: str
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """The faults and the measured values of the page as it is now: the page script and axe, before anything draws on it."""
    from ui_measure import measure_script, same_element_script

    reply = require(
        run_tool(
            tool,
            folder,
            session,
            "eval",
            "--stdin",
            text=measure_script(session_actions(folder, session)),
        )
    )
    page = json.loads(json.loads(reply))
    measured = cast(dict[str, object], page["measured"])
    if any(item["rule"] == "request-delay-missing" for item in page["found"]):
        raise ValueError(
            "the open page has no fixed request delay, because its session was opened outside this command; "
            f"close session {session} and open the page again with `browser --session {session} open <url>`"
        )
    axe = axe_on_screen(tool, folder, session)
    own = [item for item in page["found"] if item["rule"] == "contrast"]
    axe_contrast = [str(item["at"]) for item in axe if item["rule"] == "contrast"]
    if own and axe_contrast:
        same = eval_flags(
            tool,
            folder,
            session,
            same_element_script(axe_contrast, [str(item["path"]) for item in own]),
        )
        own = [item for item, flag in zip(own, same, strict=True) if not flag]
    others = [item for item in page["found"] if item["rule"] != "contrast"]
    return [
        *others,
        *axe,
        *({key: value for key, value in item.items() if key != "path"} for item in own),
    ], measured


def shoot_page(
    tool: str, root: Path, session: str, rings: list[str], name: str, width: int
) -> Path:
    """Measure the open page, hide personal data, draw rings and keep an image with its record."""
    from ui_measure import write_record

    folder = output_folder(root)
    require_readable_document(tool, folder, session)
    if not pointer_held(folder, session):
        require(run_tool(tool, folder, session, "mouse", "move", "-1", "-1"))
    findings, measured = measure_page(tool, folder, session)
    script = PAGE_SCRIPT.replace("RINGS", json.dumps(rings))
    reply = require(run_tool(tool, folder, session, "eval", "--stdin", text=script))
    page_result = json.loads(json.loads(reply))
    if missing := page_result["missing"]:
        raise ValueError(
            f"--ring {', '.join(missing)} matched no visible element at width {width}"
        )
    ring_boxes = cast(list[dict[str, int]], page_result["boxes"])
    unread_frames(tool, folder, session, width)
    require_readable_document(tool, folder, session, masked=True)
    image = folder / f"{name}-{width}.png"
    try:
        require(run_tool(tool, folder, session, "screenshot", "--full", str(image)))
        unread_frames(tool, folder, session, width)
        require_readable_document(tool, folder, session, masked=True)
        route, viewport_height, loaded_at = json.loads(
            json.loads(
                require(
                    run_tool(
                        tool,
                        folder,
                        session,
                        "eval",
                        "JSON.stringify([location.pathname, innerHeight, performance.timeOrigin])",
                    )
                )
            )
        )
        steps = [
            verb
            for stamp, verb in session_actions(folder, session)
            if stamp > loaded_at
        ][-MAX_NOTED_STEPS:]
        write_record(
            root,
            image,
            width,
            findings,
            str(route),
            ring_boxes=ring_boxes,
            measured=measured,
            image_height=int.from_bytes(image.read_bytes()[20:24], "big"),
            viewport_height=int(viewport_height),
            steps=steps,
        )
    except BaseException:
        image.unlink(missing_ok=True)
        image.with_suffix(".json").unlink(missing_ok=True)
        raise
    if findings:
        print(
            f"browser: {len(findings)} findings at {width} px in {image.name}: "
            + ", ".join(
                f"{rule} x{count}"
                for rule, count in Counter(f["rule"] for f in findings).items()
            ),
            file=sys.stderr,
        )
    return image


def capture_page(tool: str, root: Path, args: argparse.Namespace, width: int) -> Path:
    state = ["--state", args.state] if args.state and width == WIDTHS[0] else []
    steps = [
        (*state, "set", "viewport", str(width), "900"),
        ("open", args.url),
        ("wait", "--load", "networkidle"),
    ]
    for step in steps:
        require(run_tool(tool, output_folder(root), args.session, *step))
    pointer_file(output_folder(root), args.session).unlink(missing_ok=True)
    return shoot_page(tool, root, args.session, args.ring, args.name, width)


def forget(images: list[Path]) -> None:
    for image in images:
        image.unlink(missing_ok=True)
        image.with_suffix(".json").unlink(missing_ok=True)


def capture(root: Path, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="hard-eng.py browser capture")
    parser.add_argument("url")
    parser.add_argument("--session", required=True)
    parser.add_argument("--state")
    parser.add_argument("--ring", action="append", default=[])
    parser.add_argument("--name", default="capture")
    args = parser.parse_args(argv)
    if args.state:
        args.state = str(Path(args.state).resolve())
    tool, folder = ensure_tool(), output_folder(root)
    limit_sessions(tool, folder, args.session)
    images: list[Path] = []
    try:
        for width in WIDTHS:
            images.append(capture_page(tool, root, args, width))
    except BaseException:
        forget(images)
        raise
    finally:
        run_tool(tool, folder, args.session, "close")
    print("\n".join(str(image) for image in images))
    return 0


def measure(root: Path, argv: list[str]) -> int:
    """Measure and capture the open session's page at its current width, and leave the session open."""
    parser = argparse.ArgumentParser(prog="hard-eng.py browser measure")
    parser.add_argument("--session", required=True)
    parser.add_argument("--ring", action="append", default=[])
    parser.add_argument("--name", required=True)
    args = parser.parse_args(argv)
    tool, folder = ensure_tool(), output_folder(root)
    limit_sessions(tool, folder, args.session)
    width = int(
        json.loads(require(run_tool(tool, folder, args.session, "eval", "innerWidth")))
    )
    print(shoot_page(tool, root, args.session, args.ring, args.name, width))
    return 0


def environment_value(name: str, env_file: Path | None) -> str:
    if name in os.environ:
        return os.environ[name]
    if env_file is not None and env_file.is_file():
        for line in env_file.read_text().splitlines():
            key, _, value = line.removeprefix("export ").partition("=")
            if key.strip() == name:
                return value.strip().strip("'\"")
    raise ValueError(f"{name} is not set in the environment or the role's env_file")


def signin(root: Path, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="hard-eng.py browser signin")
    parser.add_argument("role")
    parser.add_argument("--session", required=True)
    args = parser.parse_args(argv)
    roles = browser_roles(
        parse_config(
            (root / "hard-eng.gates.json").read_text(), require_impact_review=False
        )
    )
    if args.role not in roles:
        raise ValueError(f"browser.roles has no role {args.role}")
    role = roles[args.role]
    env_file = root / role["env_file"] if "env_file" in role else None
    username = environment_value(role["username_env"], env_file)
    password = environment_value(role["password_env"], env_file)
    tool, folder = ensure_tool(), output_folder(root)
    limit_sessions(tool, folder, args.session)
    state = folder / "state" / f"{args.role}.json"
    login = f"{args.role}-{uuid.uuid4().hex[:12]}"
    state.parent.mkdir(exist_ok=True)

    def step(*arguments: str, text: str | None = None) -> str:
        return require(
            run_tool(tool, folder, args.session, *arguments, text=text), password
        )

    try:
        step(
            "auth",
            "save",
            login,
            "--url",
            role["url"],
            "--username",
            username,
            "--password-stdin",
            text=password,
        )
        step("auth", "login", login)
        step("state", "save", str(state))
    finally:
        run_tool(tool, folder, args.session, "auth", "delete", login)
        run_tool(tool, folder, args.session, "close")
    print(state)
    return 0


def dispatch(root: Path, argv: list[str]) -> int:
    if argv[:1] == ["capture"]:
        return capture(root, argv[1:])
    if argv[:1] == ["signin"]:
        return signin(root, argv[1:])
    if argv[:1] == ["measure"]:
        return measure(root, argv[1:])
    if reason := refusal(argv):
        print(reason, file=sys.stderr)
        return 2
    folder = output_folder(root)
    session = step_session(argv)
    steps, scripts = split_route_scripts(argv)
    tool = ensure_tool()
    limit_sessions(tool, folder, session)
    if scripts:
        keep_route_scripts(folder, session, scripts)
    record_action(folder, steps)
    record_pointer(folder, steps)
    if step_verb(steps) == "close" and SESSION_NAME.fullmatch(session):
        forget_session(folder, session)
    os.chdir(folder)
    os.execve(tool, [tool, *steps], checkout_space(folder, session))


def run(root: Path, argv: list[str]) -> int:
    """The launcher's entry for `browser` and for `look`, which shares its fast start."""
    if argv[0] == "look":
        from look import look_main

        return look_main(root, argv[1:])
    return browser_command(root, argv[1:])


def browser_command(root: Path, argv: list[str]) -> int:
    if reason := sandbox_refusal(argv):
        print(reason, file=sys.stderr)
        return 2
    try:
        return dispatch(root, argv)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        print(f"Hard Eng: {error}", file=sys.stderr)
        return 1


def add_browser_command(add_parser: Callable[..., argparse.ArgumentParser]) -> None:
    add_parser(
        "browser",
        help="Drive a real browser with agent-browser: plain steps, capture, signin",
        description=USAGE,
    )
