#!/usr/bin/env python3
"""Aggregate owned GitHub repository stack metrics without leaking private identity.

Reads GH_TOKEN from the environment, inspects languages and key manifests, and
updates only the README block between STACK markers plus the stack cards:
assets/stack-stats*.svg (languages) and assets/stack-tech*.svg (technologies).

Privacy: workflow logs of a public repository are public too, so nothing is ever
logged per repository, only totals. Output is checked for private identifiers
before anything is written, and the run aborts without touching files if it
finds one or if too many repositories could not be read.

Uses only the Python 3.12+ standard library.
"""

from __future__ import annotations

import base64
import codecs
import http.client
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from itertools import chain
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, Mapping, NamedTuple

API_ROOT = "https://api.github.com"
USER_AGENT = "jylmdev-cyber-stack-sync/1.0"
STACK_START = "<!-- STACK:START -->"
STACK_END = "<!-- STACK:END -->"
DEFAULT_OWNER = "jylmdev-cyber"
REQUEST_TIMEOUT_S = 30
MAX_RETRIES = 5
MAX_RATE_LIMIT_WAIT_S = 600
MAX_SKIPPED_RATIO = 0.10
MAX_MANIFEST_BYTES = 1_000_000
MAX_MANIFESTS_PER_REPO = 40
# Blue always sits between cyan and emerald: side by side those two are hard to
# tell apart in a stacked bar, also for readers with full color vision.
PALETTE = ("#06B6D4", "#3B82F6", "#10B981", "#1D4ED8", "#34D399", "#60A5FA")

MANIFEST_NAMES = frozenset(
    {
        "package.json",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "schema.prisma",
        "dockerfile",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
    }
)
# Third-party or generated code that some repositories commit by mistake.
IGNORED_DIRS = frozenset(
    {
        ".next",
        ".nuxt",
        ".output",
        ".venv",
        "bower_components",
        "build",
        "dist",
        "env",
        "node_modules",
        "site-packages",
        "vendor",
        "venv",
    }
)

LANGUAGE_LABELS: dict[str, str] = {
    "TypeScript": "TypeScript",
    "JavaScript": "JavaScript",
    "Python": "Python",
    "Go": "Go",
    "Vue": "Vue",
    "HTML": "HTML",
    "CSS": "CSS",
    "Astro": "Astro",
    "C#": "C#",
    "Dockerfile": "Docker",
    "Shell": "Shell",
    "PowerShell": "PowerShell",
    "PLpgSQL": "PostgreSQL",
    "SCSS": "SCSS",
}

PACKAGE_TECH: dict[str, str] = {
    "nuxt": "Nuxt",
    "vue": "Vue 3",
    "typescript": "TypeScript",
    "tailwindcss": "Tailwind CSS",
    "@tailwindcss/vite": "Tailwind CSS",
    "react": "React",
    "next": "Next.js",
    "astro": "Astro",
    "bootstrap": "Bootstrap",
    "chart.js": "Chart.js",
    "express": "Express",
    "prisma": "Prisma",
    "@prisma/client": "Prisma",
    "django": "Django",
    "djangorestframework": "Django REST Framework",
    "fastapi": "FastAPI",
    "flask": "Flask",
    "redis": "Redis",
    "django-redis": "Redis",
    "ioredis": "Redis",
    "psycopg": "PostgreSQL",
    "psycopg2": "PostgreSQL",
    "psycopg2-binary": "PostgreSQL",
    "asyncpg": "PostgreSQL",
    "pg": "PostgreSQL",
    "mysqlclient": "MySQL",
    "pymysql": "MySQL",
    "pyinstaller": "PyInstaller",
    "ffmpeg-python": "FFmpeg",
    "moviepy": "FFmpeg",
    "openpyxl": "Excel",
    "xlsxwriter": "Excel",
    "exceljs": "Excel",
    "xlsx": "Excel",
    "pandas": "Pandas",
    "reportlab": "PDF",
    "pypdf": "PDF",
    "pypdf2": "PDF",
    "weasyprint": "PDF",
    "jspdf": "PDF",
    "pdfkit": "PDF",
    "pdfmake": "PDF",
}

GO_MODULE_TECH: dict[str, str] = {
    "github.com/gin-gonic/gin": "Gin",
    "github.com/labstack/echo": "Echo",
    "github.com/gofiber/fiber": "Fiber",
    "github.com/jackc/pgx": "PostgreSQL",
    "github.com/lib/pq": "PostgreSQL",
    "github.com/redis/go-redis": "Redis",
    "gorm.io/gorm": "GORM",
    "gorm.io/driver/postgres": "PostgreSQL",
    "github.com/xuri/excelize": "Excel",
}

IMAGE_TECH: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bnode\b", re.I), "Node.js"),
    (re.compile(r"\bpython\b", re.I), "Python"),
    (re.compile(r"\bgolang\b", re.I), "Go"),
    (re.compile(r"\bpostg(?:res|is)", re.I), "PostgreSQL"),
    (re.compile(r"\bredis\b", re.I), "Redis"),
    (re.compile(r"\bmysql\b|\bmariadb\b", re.I), "MySQL"),
    (re.compile(r"\bnginx\b", re.I), "Nginx"),
)
IMAGE_LINE = re.compile(r"^\s*(?:-\s*)?(?:FROM\s+(?:--\S+\s+)*|image:\s*)(\S+)", re.I | re.M)

LAYER_FRONTEND = {
    "Astro",
    "Bootstrap",
    "Chart.js",
    "CSS",
    "HTML",
    "JavaScript",
    "Next.js",
    "Nuxt",
    "React",
    "SCSS",
    "Tailwind CSS",
    "TypeScript",
    "Vue",
    "Vue 3",
    "MDX",
}
LAYER_BACKEND = {
    "C#",
    "Django",
    "Django REST Framework",
    "Echo",
    "Express",
    "FastAPI",
    "Fiber",
    "Flask",
    "Gin",
    "Go",
    "GORM",
    "MySQL",
    "Node.js",
    "PostgreSQL",
    "Prisma",
    "Python",
    "Redis",
    "PHP",
    "Blade",
    "Smarty",
}
LAYER_TOOLING = {
    "Docker",
    "Excel",
    "FFmpeg",
    "GitHub Actions",
    "Nginx",
    "Pandas",
    "PDF",
    "PowerShell",
    "PyInstaller",
    "Shell",
    "Batchfile",
    "Makefile",
    "Inno Setup",
    "Go Template",
}


class Layer(NamedTuple):
    title: str
    color: str
    members: frozenset[str]
    # Shown first when detected; the rest follows by number of repositories.
    priority: tuple[str, ...]


LAYERS: tuple[Layer, ...] = (
    Layer(
        "Frontend",
        "#06B6D4",
        frozenset(LAYER_FRONTEND),
        ("Nuxt", "Vue 3", "TypeScript", "Tailwind CSS", "React", "Next.js", "Astro", "Chart.js"),
    ),
    Layer(
        "Backend y datos",
        "#10B981",
        frozenset(LAYER_BACKEND),
        ("Python", "Django", "Node.js", "Go", "C#", "PostgreSQL", "Redis", "Prisma"),
    ),
    Layer(
        "Automatización",
        "#3B82F6",
        frozenset(LAYER_TOOLING),
        ("Docker", "GitHub Actions", "PyInstaller", "FFmpeg", "Excel", "PDF", "Nginx"),
    ),
)


class SyncError(RuntimeError):
    """Synchronization error whose message never identifies a repository."""


class RateLimitError(SyncError):
    """The quota resets too late to wait for it; the whole run must stop."""


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str
    private: bool
    fork: bool
    default_branch: str

    def identifiers(self) -> tuple[str, ...]:
        if not self.private:
            return ()
        full = f"{self.owner}/{self.name}"
        return (
            self.name,
            full,
            f"https://github.com/{full}",
            f"https://api.github.com/repos/{full}",
            f"git@github.com:{full}",
        )


@dataclass
class Aggregate:
    language_bytes: Counter[str] = field(default_factory=Counter)
    technologies: Counter[str] = field(default_factory=Counter)
    repos_analyzed: int = 0
    public_repos: int = 0
    private_repos: int = 0
    skipped_repos: int = 0
    skip_reasons: Counter[str] = field(default_factory=Counter)


class SafeLog:
    """Prints totals, masking the token and private identifiers as a safety net."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._private_ids: list[str] = []

    def register_private(self, repo: RepoRef) -> None:
        known = {*self._private_ids, *repo.identifiers()}
        self._private_ids = sorted(known, key=len, reverse=True)

    def sanitize(self, message: str) -> str:
        text = message
        if self._token:
            text = text.replace(self._token, "***")
        for ident in self._private_ids:
            text = _replace_identifier(text, ident)
        return text

    def info(self, message: str) -> None:
        print(self.sanitize(message), flush=True)

    def warn(self, message: str) -> None:
        print(self.sanitize(f"WARN {message}"), file=sys.stderr, flush=True)


class Response(NamedTuple):
    status: int
    payload: Any
    headers: Mapping[str, str]


class GitHubClient:
    """Read-only GitHub REST client with retries, timeouts and rate-limit waits."""

    def __init__(self, token: str, log: SafeLog) -> None:
        self._token = token
        self._log = log

    def get_json(self, url: str) -> Any:
        """Return the payload, or None when the resource is missing or empty."""
        response = self._request(url)
        return None if response.status in {404, 409} else response.payload

    def paginate(self, url: str) -> list[Any]:
        items: list[Any] = []
        next_url: str | None = url
        while next_url:
            response = self._request(next_url)
            if not isinstance(response.payload, list):
                raise SyncError("unexpected repository listing payload")
            items.extend(response.payload)
            next_url = _next_link(response.headers.get("Link"))
            if next_url and not next_url.startswith(f"{API_ROOT}/"):
                raise SyncError("unexpected pagination host")
        return items

    def _request(self, url: str) -> Response:
        last_error = "request failed"
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return self._send(url)
            except urllib.error.HTTPError as exc:
                if exc.code in {404, 409}:
                    return Response(exc.code, None, exc.headers)
                last_error = f"HTTP {exc.code}"
                if _is_rate_limited(exc):
                    wait_s = _rate_limit_wait(exc.headers, attempt)
                    if wait_s > MAX_RATE_LIMIT_WAIT_S:
                        raise RateLimitError("GitHub rate limit exhausted; try again later") from None
                    self._log.warn(f"rate limited; waiting {wait_s}s")
                elif exc.code >= 500:
                    wait_s = _backoff(attempt)
                else:
                    break
            except json.JSONDecodeError:
                last_error, wait_s = "invalid JSON", _backoff(attempt)
            except (OSError, http.client.HTTPException):
                # URLError, timeouts and dropped connections all land here.
                last_error, wait_s = "network error", _backoff(attempt)
            if attempt < MAX_RETRIES:
                time.sleep(wait_s)
        raise SyncError(f"GitHub API: {last_error}")

    def _send(self, url: str) -> Response:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        # Unredirected: the token is not forwarded if the API ever redirects.
        request.add_unredirected_header("Authorization", f"Bearer {self._token}")
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_S) as response:
            raw = response.read()
            payload = json.loads(raw.decode("utf-8")) if raw else None
            return Response(response.status, payload, response.headers)


def _backoff(attempt: int) -> int:
    return min(2**attempt, 20)


def _is_rate_limited(exc: urllib.error.HTTPError) -> bool:
    """Tell a rate limit apart from a 403 caused by missing token permissions."""
    if exc.code == 429:
        return True
    if exc.code != 403:
        return False
    if exc.headers.get("Retry-After") or exc.headers.get("X-RateLimit-Remaining") == "0":
        return True
    try:
        return b"rate limit" in exc.read().lower()
    except (OSError, http.client.HTTPException):
        return False


def _rate_limit_wait(headers: Mapping[str, str], attempt: int) -> int:
    try:
        retry_after = headers.get("Retry-After")
        if retry_after:
            return max(int(retry_after), 1)
        reset = headers.get("X-RateLimit-Reset")
        if reset and headers.get("X-RateLimit-Remaining") == "0":
            return max(int(reset) - int(time.time()) + 1, 1)
    except ValueError:
        pass
    # Secondary limits without headers: GitHub asks for at least one minute.
    return 60 * attempt


def _next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        section = part.strip()
        if 'rel="next"' not in section:
            continue
        start = section.find("<")
        end = section.find(">")
        if start != -1 and end != -1:
            return section[start + 1 : end]
    return None


def env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def load_token() -> str:
    token = os.environ.get("GH_TOKEN", "").strip()
    if not token:
        raise SyncError("GH_TOKEN is required")
    return token


def list_owned_repos(
    client: GitHubClient,
    owner: str,
    log: SafeLog,
) -> list[RepoRef]:
    """List every owned repository and register the private ones for masking."""
    query = urllib.parse.urlencode(
        {
            "affiliation": "owner",
            "visibility": "all",
            "per_page": "100",
            "sort": "full_name",
        }
    )
    payload = client.paginate(f"{API_ROOT}/user/repos?{query}")
    repos: list[RepoRef] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        repo_owner = str((item.get("owner") or {}).get("login") or "")
        if repo_owner.lower() != owner.lower():
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        repo = RepoRef(
            owner=repo_owner,
            name=name,
            private=bool(item.get("private")),
            fork=bool(item.get("fork")),
            default_branch=str(item.get("default_branch") or "main"),
        )
        if repo.private:
            log.register_private(repo)
        repos.append(repo)
    return repos


def decode_content(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("encoding") != "base64":
        return None
    size = int(payload.get("size") or 0)
    if size > MAX_MANIFEST_BYTES:
        return None
    content = payload.get("content")
    if not isinstance(content, str):
        return None
    try:
        raw = base64.b64decode(content, validate=False)
    except (ValueError, TypeError):
        return None
    # PowerShell's `pip freeze > requirements.txt` writes UTF-16 with a BOM.
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    return raw.decode("utf-8-sig", errors="replace")


def normalize_pkg_name(raw: str) -> str:
    name = raw.strip().strip("\"'").lower()
    name = name.split("[", 1)[0]
    name = re.split(r"[<>=!~; ]", name, maxsplit=1)[0]
    return name.strip()


def detect_from_package_json(text: str) -> set[str]:
    found: set[str] = set()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return found
    if not isinstance(data, dict):
        return found
    buckets = [
        data.get("dependencies"),
        data.get("devDependencies"),
        data.get("peerDependencies"),
        data.get("optionalDependencies"),
    ]
    versions: dict[str, str] = {}
    for bucket in buckets:
        if isinstance(bucket, dict):
            versions.update((str(key).lower(), str(value)) for key, value in bucket.items())
    names = set(versions)
    if any(name.startswith("nuxt") for name in names):
        found.add("Nuxt")
    for name in names:
        mapped = PACKAGE_TECH.get(name)
        if mapped:
            found.add(mapped)
        if name.startswith("@nuxt/"):
            found.add("Nuxt")
        if name.startswith("@tailwindcss/"):
            found.add("Tailwind CSS")
    if re.match(r"\D*2(?:\D|$)", versions.get("vue", "")):
        found.discard("Vue 3")
        found.add("Vue")
    engines = data.get("engines")
    if isinstance(engines, dict) and "node" in engines:
        found.add("Node.js")
    if names:
        found.add("Node.js")
    return found


def _iter_requirement_names(values: Iterable[Any]) -> Iterable[str]:
    for value in values:
        if isinstance(value, str):
            yield normalize_pkg_name(value)


def detect_from_pyproject(text: str) -> set[str]:
    found: set[str] = set()
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return found
    names: set[str] = set()
    project = data.get("project")
    if isinstance(project, dict):
        names.update(_iter_requirement_names(project.get("dependencies") or []))
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for group in optional.values():
                if isinstance(group, list):
                    names.update(_iter_requirement_names(group))
    poetry = (data.get("tool") or {}).get("poetry") if isinstance(data.get("tool"), dict) else None
    if isinstance(poetry, dict):
        deps = poetry.get("dependencies")
        if isinstance(deps, dict):
            names.update(normalize_pkg_name(str(key)) for key in deps if str(key).lower() != "python")
        groups = poetry.get("group")
        if isinstance(groups, dict):
            for group in groups.values():
                if isinstance(group, dict) and isinstance(group.get("dependencies"), dict):
                    names.update(normalize_pkg_name(str(key)) for key in group["dependencies"])
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group in groups.values():
            if isinstance(group, list):
                names.update(_iter_requirement_names(group))
    for name in names:
        mapped = PACKAGE_TECH.get(name)
        if mapped:
            found.add(mapped)
    if names:
        found.add("Python")
    return found


def detect_from_requirements(text: str) -> set[str]:
    found: set[str] = set()
    names: set[str] = set()
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        names.add(normalize_pkg_name(stripped))
    for name in names:
        mapped = PACKAGE_TECH.get(name)
        if mapped:
            found.add(mapped)
    if names:
        found.add("Python")
    return found


def detect_from_gomod(text: str) -> set[str]:
    found: set[str] = {"Go"}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("module "):
            continue
        if stripped in {"require (", ")"}:
            continue
        if stripped.startswith("require "):
            stripped = stripped[len("require ") :]
        module = stripped.split()[0]
        for prefix, tech in GO_MODULE_TECH.items():
            if module == prefix or module.startswith(prefix + "/"):
                found.add(tech)
    return found


def detect_from_prisma(text: str) -> set[str]:
    found = {"Prisma"}
    for match in re.finditer(r'provider\s*=\s*"([^"]+)"', text):
        provider = match.group(1).lower()
        if provider in {"postgresql", "postgres"}:
            found.add("PostgreSQL")
        elif provider == "mysql":
            found.add("MySQL")
        elif provider == "redis":
            found.add("Redis")
    return found


def detect_from_docker_text(text: str) -> set[str]:
    """Read base images only, so comments, paths and commands add no false hits."""
    found = {"Docker"}
    images = "\n".join(IMAGE_LINE.findall(text))
    for pattern, tech in IMAGE_TECH:
        if pattern.search(images):
            found.add(tech)
    if re.search(r"^[^#\n]*\bffmpeg\b", text, re.I | re.M):
        found.add("FFmpeg")
    return found


def detect_technologies(path: str, text: str) -> set[str]:
    name = path.rsplit("/", 1)[-1].lower()
    if name == "package.json":
        return detect_from_package_json(text)
    if name == "pyproject.toml":
        return detect_from_pyproject(text)
    if name == "requirements.txt":
        return detect_from_requirements(text)
    if name == "go.mod":
        return detect_from_gomod(text)
    if name == "schema.prisma":
        return detect_from_prisma(text)
    return detect_from_docker_text(text)


def repo_api_url(repo: RepoRef, suffix: str) -> str:
    owner, name = urllib.parse.quote(repo.owner), urllib.parse.quote(repo.name)
    return f"{API_ROOT}/repos/{owner}/{name}/{suffix}"


def fetch_languages(client: GitHubClient, repo: RepoRef) -> dict[str, int]:
    payload = client.get_json(repo_api_url(repo, "languages"))
    if not isinstance(payload, dict):
        return {}
    languages: dict[str, int] = {}
    for key, value in payload.items():
        try:
            languages[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return languages


def fetch_file_paths(client: GitHubClient, repo: RepoRef) -> list[str]:
    """List the files of the default branch; empty repositories return nothing."""
    branch = urllib.parse.quote(repo.default_branch, safe="")
    payload = client.get_json(repo_api_url(repo, f"git/trees/{branch}?recursive=1"))
    if not isinstance(payload, dict):
        return []
    return [
        str(entry.get("path") or "")
        for entry in payload.get("tree") or []
        if isinstance(entry, dict) and entry.get("type") == "blob"
    ]


def select_manifests(paths: Iterable[str]) -> list[str]:
    """Pick manifests at any depth (monorepos), closest to the root first."""
    selected = []
    for path in paths:
        *folders, name = path.lower().split("/")
        if name in MANIFEST_NAMES and IGNORED_DIRS.isdisjoint(folders):
            selected.append(path)
    selected.sort(key=lambda path: (path.count("/"), path))
    return selected[:MAX_MANIFESTS_PER_REPO]


def uses_github_actions(paths: Iterable[str]) -> bool:
    return any(re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path) for path in paths)


def fetch_manifest(client: GitHubClient, repo: RepoRef, path: str) -> str | None:
    ref = urllib.parse.quote(repo.default_branch, safe="")
    url = repo_api_url(repo, f"contents/{urllib.parse.quote(path)}?ref={ref}")
    return decode_content(client.get_json(url))


def inspect_repo(
    client: GitHubClient,
    repo: RepoRef,
) -> tuple[dict[str, int], set[str]]:
    languages = fetch_languages(client, repo)
    techs: set[str] = set()
    labeled: dict[str, int] = {}
    for language, nbytes in languages.items():
        label = LANGUAGE_LABELS.get(language, language)
        labeled[label] = labeled.get(label, 0) + nbytes
        techs.add(label)
    paths = fetch_file_paths(client, repo)
    for manifest in select_manifests(paths):
        text = fetch_manifest(client, repo, manifest)
        if not text:
            continue
        techs.update(detect_technologies(manifest, text))
    if uses_github_actions(paths):
        techs.add("GitHub Actions")
    return labeled, techs


def aggregate_repos(client: GitHubClient, repos: list[RepoRef], log: SafeLog) -> Aggregate:
    aggregate = Aggregate()
    lock = Lock()

    def worker(repo: RepoRef) -> None:
        try:
            labeled, techs = inspect_repo(client, repo)
        except RateLimitError:
            raise
        except Exception as exc:  # one broken repository must not stop the rest
            reason = str(exc) if isinstance(exc, SyncError) else "unexpected error"
            with lock:
                aggregate.skipped_repos += 1
                aggregate.skip_reasons[reason] += 1
            return
        with lock:
            aggregate.language_bytes.update(labeled)
            aggregate.technologies.update(techs)
            aggregate.repos_analyzed += 1
            if repo.private:
                aggregate.private_repos += 1
            else:
                aggregate.public_repos += 1

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(worker, repo) for repo in repos]
        try:
            for future in as_completed(futures):
                future.result()
        except RateLimitError:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    for reason, count in sorted(aggregate.skip_reasons.items()):
        log.warn(f"{count} repositories skipped: {reason}")
    return aggregate


def assert_enough_data(aggregate: Aggregate) -> None:
    """Keep the last good README instead of publishing a mostly failed run."""
    total = aggregate.repos_analyzed + aggregate.skipped_repos
    if aggregate.repos_analyzed == 0:
        raise SyncError("no repositories could be analyzed; check the token permissions")
    if aggregate.skipped_repos / total > MAX_SKIPPED_RATIO:
        raise SyncError(f"{aggregate.skipped_repos} of {total} repositories failed; nothing was written")


def sorted_techs(counter: Counter[str]) -> list[str]:
    return [name for name, _count in sorted(counter.items(), key=lambda item: (-item[1], item[0].lower()))]


def published_techs(aggregate: Aggregate) -> list[str]:
    techs = sorted_techs(aggregate.technologies)
    if "Vue 3" in techs and "Vue" in techs:
        techs.remove("Vue")  # the .vue file language would repeat the framework
    return techs


def text_width(text: str, font_size: float) -> float:
    """Estimate a text width; an SVG shown as an image cannot measure its text."""

    def advance(char: str) -> float:
        if char in "il.,jtfrI ":
            return 0.29
        if char in "MWm":
            return 0.86
        return 0.65 if char.isupper() else 0.54

    return sum(map(advance, text)) * font_size


def layer_lines(aggregate: Aggregate, layer: Layer) -> list[list[str]]:
    """Technologies of one layer as at most two lines that fit in the card."""
    detected = [tech for tech in published_techs(aggregate) if tech in layer.members]
    ordered = [tech for tech in layer.priority if tech in detected]
    ordered += [tech for tech in detected if tech not in layer.priority]
    lines: list[list[str]] = []
    for tech in ordered[:MAX_TECHS]:
        if lines and text_width(", ".join([*lines[-1], tech, ""]), TECH_SIZE) <= CARD_INNER - 16:
            lines[-1].append(tech)
        elif len(lines) < 2:
            lines.append([tech])
        else:
            break
    return lines


def _picture(name: str, alt: str) -> list[str]:
    return [
        "<picture>",
        f'  <source media="(prefers-color-scheme: dark)" srcset="./assets/{name}.svg">',
        f'  <source media="(prefers-color-scheme: light)" srcset="./assets/{name}-light.svg">',
        f'  <img alt="{_xml_escape(alt)}" src="./assets/{name}.svg" width="{CARD_WIDTH}">',
        "</picture>",
    ]


def render_stack_markdown(aggregate: Aggregate) -> str:
    """The cards are images, so their alt text carries the same information."""
    languages = ", ".join(f"{name} {share * 100:.1f}%" for name, share in language_shares(aggregate))
    layers = " ".join(
        f"{layer.title}: {', '.join(chain.from_iterable(lines))}."
        for layer in LAYERS
        if (lines := layer_lines(aggregate, layer))
    )
    return "\n".join(
        [
            STACK_START,
            "",
            "<p>",
            *_picture("stack-stats", f"Lenguajes de {aggregate.repos_analyzed} repositorios: {languages}."),
            *_picture("stack-tech", f"Tecnologías. {layers}"),
            "</p>",
            "",
            f"<sub>Datos agregados de {aggregate.public_repos} repositorios públicos y "
            f"{aggregate.private_repos} privados. Se actualiza cada lunes.</sub>",
            "",
            STACK_END,
        ]
    )


@dataclass(frozen=True)
class ChartTheme:
    surface: str
    panel: str
    border: str
    title: str
    text: str
    muted: str
    other: str
    link: str
    glow: float


DARK_THEME = ChartTheme(
    surface="#0B1220",
    panel="#111B2D",
    border="#22304A",
    title="#F8FAFC",
    text="#CBD5E1",
    muted="#94A3B8",
    other="#475569",
    link="#22D3EE",
    glow=0.16,
)
LIGHT_THEME = ChartTheme(
    surface="#FFFFFF",
    panel="#FFFFFF",
    border="#D5DEE9",
    title="#0F172A",
    text="#334155",
    muted="#526077",
    other="#94A3B8",
    link="#0E7490",
    glow=0.12,
)
FONT = "Segoe UI, Inter, Helvetica, Arial, sans-serif"
# Two cards plus the space between them fill GitHub's 846px column; on phones they
# stack and stay readable, which one wide card would not. The transparent gutter
# keeps cards apart, since Markdown offers no margins.
CARD_WIDTH, CARD_GUTTER, CARD_PADDING, CARD_HEIGHT = 420, 3, 20, 276
CARD_INNER = CARD_WIDTH - 2 * CARD_GUTTER - 2 * CARD_PADDING
BAR_Y, BAR_HEIGHT, BAR_GAP = 104, 14, 2
MAX_TECHS, TECH_SIZE = 8, 15


def language_shares(aggregate: Aggregate) -> list[tuple[str, float]]:
    """Top languages by bytes plus "Otros", as fractions that add up to one."""
    total = sum(aggregate.language_bytes.values())
    if not total:
        return []
    top = sorted_techs(aggregate.language_bytes)[: len(PALETTE)]
    shares = [(name, aggregate.language_bytes[name] / total) for name in top]
    rest = total - sum(aggregate.language_bytes[name] for name in top)
    if rest:
        shares.append(("Otros", rest / total))
    return shares


def _card(title: str, theme: ChartTheme, body: Iterable[str]) -> str:
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {CARD_WIDTH} {CARD_HEIGHT + 2 * CARD_GUTTER}" '
            f'role="img" aria-labelledby="title" font-family="{FONT}">',
            f'  <title id="title">{title}</title>',
            f'  <rect x="{CARD_GUTTER + 0.5}" y="0.5" width="{CARD_WIDTH - 2 * CARD_GUTTER - 1}" '
            f'height="{CARD_HEIGHT - 1}" rx="12" fill="{theme.surface}" stroke="{theme.border}"/>',
            f'  <g transform="translate({CARD_GUTTER + CARD_PADDING} 0)">',
            *[f"    {part}" for part in body],
            "  </g>",
            "</svg>",
            "",
        ]
    )


def render_languages_card(aggregate: Aggregate, theme: ChartTheme = DARK_THEME) -> str:
    half = CARD_INNER // 2
    body: list[str] = []
    totals = (
        (aggregate.repos_analyzed, "repositorios"),
        (len(published_techs(aggregate)), "tecnologías"),
    )
    for index, (value, label) in enumerate(totals):
        body.append(
            f'<text x="{index * half}" y="50" fill="{theme.title}" font-size="34" font-weight="700" '
            f'letter-spacing="-0.5">{value}</text>'
            f'<text x="{index * half}" y="76" fill="{theme.muted}" font-size="15">{label}</text>'
        )
    shares = language_shares(aggregate)
    drawable = CARD_INNER - BAR_GAP * max(len(shares) - 1, 0)
    x = 0.0
    bars: list[str] = []
    legend: list[str] = []
    for index, (name, share) in enumerate(shares):
        color = PALETTE[index] if index < len(PALETTE) else theme.other
        width = drawable * share
        bars.append(
            f'<rect x="{x:.1f}" y="{BAR_Y}" width="{width:.1f}" height="{BAR_HEIGHT}" fill="{color}"/>'
        )
        x += width + BAR_GAP
        column, row = divmod(index, 4)
        left, base = column * (half + 10), 154 + row * 31
        legend.append(
            f'<circle cx="{left + 5}" cy="{base - 5}" r="5" fill="{color}"/>'
            f'<text x="{left + 18}" y="{base}" fill="{theme.text}" font-size="15">{_xml_escape(name)}</text>'
            f'<text x="{left + half - 14}" y="{base}" text-anchor="end" fill="{theme.muted}" '
            f'font-size="15">{share * 100:.1f}%</text>'
        )
    body += [
        "<style>",
        "  .bar { animation: grow 1.2s ease-out both; }",
        "  @keyframes grow { from { transform: scaleX(0); } }",
        "  @media (prefers-reduced-motion: reduce) { .bar { animation: none; } }",
        "</style>",
        f'<clipPath id="track"><rect y="{BAR_Y}" width="{CARD_INNER}" height="{BAR_HEIGHT}" rx="7"/></clipPath>',
        f'<g clip-path="url(#track)"><g class="bar">{"".join(bars)}</g></g>',
        *legend,
    ]
    return _card("Lenguajes de los repositorios propios", theme, body)


def render_tech_card(aggregate: Aggregate, theme: ChartTheme = DARK_THEME) -> str:
    body: list[str] = []
    top = 24
    for layer in LAYERS:
        lines = layer_lines(aggregate, layer)
        if not lines:
            continue
        body.append(
            f'<rect y="{top}" width="4" height="66" rx="2" fill="{layer.color}"/>'
            f'<text x="16" y="{top + 14}" fill="{theme.title}" font-size="16" '
            f'font-weight="600">{_xml_escape(layer.title)}</text>'
        )
        for index, techs in enumerate(lines):
            line = ", ".join(techs) + ("," if index < len(lines) - 1 else "")
            body.append(
                f'<text x="16" y="{top + 39 + index * 22}" fill="{theme.text}" '
                f'font-size="{TECH_SIZE}">{_xml_escape(line)}</text>'
            )
        top += 84
    return _card("Tecnologías por capa", theme, body)


def _identifier_pattern(ident: str) -> re.Pattern[str]:
    return re.compile(
        rf"(?<![A-Za-z0-9._-]){re.escape(ident)}(?![A-Za-z0-9._-])",
        re.IGNORECASE,
    )


def _replace_identifier(text: str, ident: str) -> str:
    if not ident:
        return text
    return _identifier_pattern(ident).sub("[private-repo]", text)


def _contains_identifier(text: str, ident: str) -> bool:
    if not ident:
        return False
    return _identifier_pattern(ident).search(text) is not None


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def replace_stack_block(readme: str, block: str) -> str:
    start = readme.find(STACK_START)
    end = readme.find(STACK_END)
    if start == -1 or end == -1 or end < start:
        raise SyncError("README.md is missing STACK markers")
    end += len(STACK_END)
    return readme[:start] + block + readme[end:]


def published_vocabulary() -> frozenset[str]:
    """Technology names we publish; a private repo called "django" is no leak."""
    labels = LAYER_FRONTEND | LAYER_BACKEND | LAYER_TOOLING | set(LANGUAGE_LABELS)
    return frozenset(label.lower() for label in labels)


def assert_no_leaks(text: str, token: str, repos: Iterable[RepoRef]) -> None:
    if token and token in text:
        raise SyncError("generated output contains the access token")
    vocabulary = published_vocabulary()
    for repo in repos:
        for ident in repo.identifiers():
            if ident.lower() in vocabulary:
                continue
            if _contains_identifier(text, ident):
                raise SyncError(
                    "README.md or a generated file mentions a private repository; nothing was written"
                )


def write_if_changed(path: Path, content: str) -> bool:
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    if previous == content:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return True


def main() -> int:
    try:
        token = load_token()
        log = SafeLog(token)
        owner = os.environ.get("GITHUB_OWNER", "").strip() or DEFAULT_OWNER
        exclude_forks = env_flag("EXCLUDE_FORKS", True)
        root = repo_root()
        readme_path = root / "README.md"

        client = GitHubClient(token, log)
        owned = list_owned_repos(client, owner, log)
        selected = [repo for repo in owned if not (exclude_forks and repo.fork)]
        log.info(f"repositories selected: {len(selected)} (exclude_forks={exclude_forks})")
        if not any(repo.private for repo in owned):
            log.warn("the token sees no private repositories; check its repository access")

        aggregate = aggregate_repos(client, selected, log)
        assert_enough_data(aggregate)
        readme = readme_path.read_text(encoding="utf-8")
        outputs = {
            readme_path: replace_stack_block(readme, render_stack_markdown(aggregate)),
            root / "assets/stack-stats.svg": render_languages_card(aggregate, DARK_THEME),
            root / "assets/stack-stats-light.svg": render_languages_card(aggregate, LIGHT_THEME),
            root / "assets/stack-tech.svg": render_tech_card(aggregate, DARK_THEME),
            root / "assets/stack-tech-light.svg": render_tech_card(aggregate, LIGHT_THEME),
        }
        # Check everything before writing anything.
        for content in outputs.values():
            assert_no_leaks(content, token, owned)
        changed = [write_if_changed(path, content) for path, content in outputs.items()]
        log.info(
            f"sync complete: analyzed={aggregate.repos_analyzed} "
            f"skipped={aggregate.skipped_repos} files_changed={sum(changed)}"
        )
        return 0
    except SyncError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
