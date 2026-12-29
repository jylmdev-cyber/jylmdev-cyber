from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from scripts import build_assets, sync_stack
from scripts.sync_stack import (
    STACK_END,
    STACK_START,
    Aggregate,
    RepoRef,
    SafeLog,
    SyncError,
    assert_enough_data,
    assert_no_leaks,
    decode_content,
    detect_from_docker_text,
    detect_from_package_json,
    detect_from_pyproject,
    detect_from_requirements,
    load_token,
    replace_stack_block,
    render_stack_markdown,
    render_languages_card,
    render_tech_card,
    select_manifests,
)


class SyncStackTests(unittest.TestCase):
    def test_package_json_detects_frontend_stack(self) -> None:
        found = detect_from_package_json(
            '{"dependencies":{"nuxt":"4.0.0","vue":"3.5.0"},'
            '"devDependencies":{"typescript":"5.0.0","tailwindcss":"4.0.0"}}'
        )
        self.assertIn("Nuxt", found)
        self.assertIn("Vue 3", found)
        self.assertIn("TypeScript", found)
        self.assertIn("Tailwind CSS", found)

    def test_python_manifests_detect_backend_and_tooling(self) -> None:
        pyproject = detect_from_pyproject(
            '[project]\ndependencies = ["Django>=5", "psycopg[binary]", "openpyxl"]\n'
        )
        requirements = detect_from_requirements("pyinstaller\nffmpeg-python\n")
        self.assertIn("Django", pyproject)
        self.assertIn("PostgreSQL", pyproject)
        self.assertIn("Excel", pyproject)
        self.assertIn("PyInstaller", requirements)
        self.assertIn("FFmpeg", requirements)

    def test_readme_markers_preserve_manual_sections(self) -> None:
        original = (
            "# Title\n\nmanual intro\n\n"
            f"{STACK_START}\nold\n{STACK_END}\n\n"
            "manual footer\n"
        )
        updated = replace_stack_block(original, f"{STACK_START}\nnew\n{STACK_END}")
        self.assertIn("manual intro", updated)
        self.assertIn("manual footer", updated)
        self.assertIn("new", updated)
        self.assertNotIn("old", updated)

    def test_missing_markers_fail_closed(self) -> None:
        with self.assertRaises(SyncError):
            replace_stack_block("# no markers\n", f"{STACK_START}\n{STACK_END}")

    def test_private_identifiers_are_rejected_in_output(self) -> None:
        repo = RepoRef(
            owner="jylmdev-cyber",
            name="secret-internal-app",
            private=True,
            fork=False,
            default_branch="main",
        )
        with self.assertRaises(SyncError):
            assert_no_leaks(
                "stack uses secret-internal-app",
                "ghp_example_token_value",
                [repo])
        with self.assertRaises(SyncError):
            assert_no_leaks(
                "token ghp_example_token_value leaked",
                "ghp_example_token_value",
                [repo])

    def test_private_name_does_not_flag_longer_public_repo(self) -> None:
        repo = RepoRef(
            owner="jylmdev-cyber",
            name="secret-internal-app",
            private=True,
            fork=False,
            default_branch="main",
        )
        log = SafeLog("token-value")
        log.register_private(repo)
        assert_no_leaks(
            "public repo secret-internal-app-v2",
            "token-value",
            [repo])
        sanitized = log.sanitize("processed public:secret-internal-app-v2")
        self.assertEqual(sanitized, "processed public:secret-internal-app-v2")

    def test_generated_artifacts_omit_private_identity(self) -> None:
        aggregate = Aggregate()
        aggregate.language_bytes["Python"] = 1200
        aggregate.technologies["Django"] = 2
        aggregate.technologies["Docker"] = 1
        aggregate.repos_analyzed = 3
        aggregate.public_repos = 2
        aggregate.private_repos = 1
        markdown = render_stack_markdown(aggregate)
        svg = render_languages_card(aggregate) + render_tech_card(aggregate)
        repo = RepoRef(
            owner="jylmdev-cyber",
            name="secret-internal-app",
            private=True,
            fork=False,
            default_branch="main",
        )
        assert_no_leaks(markdown, "token-value", [repo])
        assert_no_leaks(svg, "token-value", [repo])
        self.assertNotIn("secret-internal-app", markdown)
        self.assertNotIn("secret-internal-app", svg)
        self.assertIn("Backend y datos: Django. Automatización: Docker.", markdown)
        self.assertIn("Python 100.0%", markdown)
        for text in (">Django</text>", ">Docker</text>", ">3</text>"):
            self.assertIn(text, svg)
        self.assertIn("2 repositorios públicos y 1 privados", markdown)

    def test_priority_technologies_come_first_and_fit_in_two_lines(self) -> None:
        for layer in sync_stack.LAYERS:
            self.assertLessEqual(set(layer.priority), layer.members)
            aggregate = Aggregate()
            for tech in layer.members:
                aggregate.technologies[tech] = 1
            aggregate.technologies["Smarty"] = 99
            lines = sync_stack.layer_lines(aggregate, layer)
            self.assertLessEqual(len(lines), 2)
            shown = tuple(tech for line in lines for tech in line)
            self.assertEqual(shown[: len(layer.priority)], layer.priority)

    def test_undetected_technologies_are_not_shown(self) -> None:
        aggregate = Aggregate()
        aggregate.technologies["Go"] = 1
        self.assertNotIn("Nuxt", render_tech_card(aggregate) + render_stack_markdown(aggregate))

    def test_project_cards_match_the_readme(self) -> None:
        root = sync_stack.repo_root()
        readme = (root / "README.md").read_text(encoding="utf-8")
        for project in build_assets.PROJECTS:
            self.assertIn(f"{project.repo}: {project.summary}", readme)
            for suffix, theme in (("dark", sync_stack.DARK_THEME), ("light", sync_stack.LIGHT_THEME)):
                card = root / f"assets/projects/{project.repo}-{suffix}.svg"
                self.assertEqual(
                    card.read_text(encoding="utf-8"),
                    build_assets.render_project(project, theme, root),
                    "run: python -m scripts.build_assets",
                )

    def test_missing_token_fails_closed(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SyncError):
                load_token()

    def test_logger_redacts_private_name_and_token(self) -> None:
        repo = RepoRef(
            owner="jylmdev-cyber",
            name="secret-internal-app",
            private=True,
            fork=False,
            default_branch="main",
        )
        log = SafeLog("super-secret-token")
        log.register_private(repo)
        sanitized = log.sanitize(
            "failed https://api.github.com/repos/jylmdev-cyber/secret-internal-app "
            "with super-secret-token"
        )
        self.assertNotIn("secret-internal-app", sanitized)
        self.assertNotIn("super-secret-token", sanitized)

    def test_write_roundtrip_uses_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            path.write_text(
                f"keep\n{STACK_START}\nplaceholder\n{STACK_END}\nkeep-end\n",
                encoding="utf-8",
            )
            text = path.read_text(encoding="utf-8")
            updated = replace_stack_block(text, f"{STACK_START}\nblock\n{STACK_END}")
            path.write_text(updated, encoding="utf-8")
            final = path.read_text(encoding="utf-8")
            self.assertTrue(final.startswith("keep\n"))
            self.assertTrue(final.endswith("keep-end\n"))

    def test_manifests_are_found_in_subfolders_but_not_in_vendored_code(self) -> None:
        paths = [
            "frontend/package.json",
            "node_modules/x/package.json",
            "backend/requirements.txt",
            "Dockerfile",
            "docs/readme.md",
        ]
        self.assertEqual(
            select_manifests(paths),
            ["Dockerfile", "backend/requirements.txt", "frontend/package.json"],
        )

    def test_docker_detection_reads_images_only(self) -> None:
        found = detect_from_docker_text(
            "# go to redis\nFROM --platform=linux/amd64 python:3.12-slim\nRUN apt-get install -y ffmpeg\n"
        )
        self.assertEqual(found, {"Docker", "Python", "FFmpeg"})
        compose = detect_from_docker_text('services:\n  db:\n    image: "postgres:16"\n')
        self.assertEqual(compose, {"Docker", "PostgreSQL"})

    def test_utf16_requirements_are_decoded(self) -> None:
        raw = "Django==5.0\n".encode("utf-16")
        payload = {"encoding": "base64", "content": base64.b64encode(raw).decode(), "size": len(raw)}
        self.assertIn("Django", detect_from_requirements(decode_content(payload) or ""))

    def test_vue_2_is_not_reported_as_vue_3(self) -> None:
        self.assertNotIn("Vue 3", detect_from_package_json('{"dependencies":{"vue":"^2.6.14"}}'))

    def test_private_repo_named_like_a_technology_is_not_a_leak(self) -> None:
        repo = RepoRef("jylmdev-cyber", "django", True, False, "main")
        assert_no_leaks("badge Django", "token-value", [repo])
        with self.assertRaises(SyncError):
            assert_no_leaks("see jylmdev-cyber/django", "token-value", [repo])

    def test_chart_shares_include_the_rest(self) -> None:
        aggregate = Aggregate()
        for index in range(9):
            aggregate.language_bytes[f"L{index}"] = 100 - index
        shares = sync_stack.language_shares(aggregate)
        self.assertEqual(shares[-1][0], "Otros")
        self.assertAlmostEqual(sum(share for _name, share in shares), 1.0)

    def test_mostly_failed_run_is_rejected(self) -> None:
        with self.assertRaises(SyncError):
            assert_enough_data(Aggregate(repos_analyzed=8, skipped_repos=2))
        assert_enough_data(Aggregate(repos_analyzed=19, skipped_repos=1))


TOKEN = "test-token-value"
README = f"# manual\n{STACK_START}\nold\n{STACK_END}\nfooter\n"


class FakeGitHub(BaseHTTPRequestHandler):
    """Two pages of repositories: monorepo, empty, flaky, private fork, public."""

    broken = False
    rate_limited = False
    hits: dict[str, int] = {}

    def log_message(self, *_args: object) -> None:
        pass

    def reply(self, status: int, payload: object, **headers: str) -> None:
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(json.dumps(payload).encode())

    def do_GET(self) -> None:
        path = self.path
        self.hits[path] = self.hits.get(path, 0) + 1
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self.reply(401, {})
        if path.startswith("/user/repos"):
            def repo(name: str, private: bool, fork: bool = False) -> dict[str, object]:
                return {
                    "name": name,
                    "owner": {"login": "jylmdev-cyber"},
                    "private": private,
                    "fork": fork,
                    "default_branch": "main",
                }

            if "page=2" in path:
                return self.reply(200, [repo("hidden-fork", True, True), repo("open-tool", False)])
            link = f'<{sync_stack.API_ROOT}/user/repos?page=2>; rel="next"'
            return self.reply(200, [repo("hidden-mono", True), repo("hidden-empty", True)], Link=link)
        if self.rate_limited:
            reset = str(int(time.time()) + 3000)
            return self.reply(403, {}, X_RateLimit_Remaining="0", X_RateLimit_Reset=reset)
        if self.broken:
            return self.reply(403, {"message": "Resource not accessible by personal access token"})
        if "hidden-empty" in path:
            return self.reply(200, {}) if path.endswith("/languages") else self.reply(409, {})
        if path.endswith("/languages"):
            if "open-tool" in path and self.hits[path] == 1:
                return self.reply(502, {})
            return self.reply(200, {"Python": 300} if "open-tool" in path else {"Vue": 700})
        if "/git/trees/" in path:
            files = ["web/package.json", ".github/workflows/ci.yml"] if "hidden-mono" in path else []
            return self.reply(200, {"tree": [{"path": name, "type": "blob"} for name in files]})
        content = base64.b64encode(b'{"dependencies":{"nuxt":"^4.0.0"}}').decode()
        return self.reply(200, {"encoding": "base64", "content": content, "size": 34})


class EndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeGitHub.hits = {}
        FakeGitHub.broken = FakeGitHub.rate_limited = False
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.readme = self.root / "README.md"
        self.readme.write_text(README, encoding="utf-8", newline="\n")
        for patcher in (
            patch.object(sync_stack, "API_ROOT", f"http://127.0.0.1:{server.server_port}"),
            patch.object(sync_stack, "repo_root", lambda: self.root),
            patch.object(sync_stack.time, "sleep", lambda _seconds: None),
            patch.dict(os.environ, {"GH_TOKEN": TOKEN}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_sync(self) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = sync_stack.main()
        return code, output.getvalue()

    def test_full_run_is_private_and_idempotent(self) -> None:
        code, output = self.run_sync()
        self.assertEqual(code, 0, output)
        readme = self.readme.read_text(encoding="utf-8")
        self.assertIn("Lenguajes de 3 repositorios", readme)
        self.assertIn("Frontend: Nuxt", readme)
        self.assertIn("Automatización: GitHub Actions", readme)
        self.assertTrue(readme.startswith("# manual\n") and readme.endswith("\nfooter\n"))
        files = [path for path in self.root.rglob("*") if path.is_file()]
        self.assertEqual(len(files), 5)
        for text in [output, *(path.read_text(encoding="utf-8") for path in files)]:
            self.assertNotIn("hidden", text)
            self.assertNotIn("open-tool", text)
            self.assertNotIn(TOKEN, text)
        code, output = self.run_sync()
        self.assertEqual(code, 0)
        self.assertIn("files_changed=0", output)

    def test_missing_permissions_leave_the_readme_untouched(self) -> None:
        FakeGitHub.broken = True
        code, output = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("HTTP 403", output)
        self.assertNotIn("hidden", output)
        self.assertEqual(self.readme.read_text(encoding="utf-8"), README)
        self.assertEqual(max(FakeGitHub.hits.values()), 1)  # permission errors are not retried

    def test_exhausted_quota_stops_without_writing(self) -> None:
        FakeGitHub.rate_limited = True
        code, output = self.run_sync()
        self.assertEqual(code, 1)
        self.assertIn("rate limit", output)
        self.assertEqual(self.readme.read_text(encoding="utf-8"), README)

    def test_private_fork_in_manual_text_blocks_the_run(self) -> None:
        self.readme.write_text(README + "hidden-fork\n", encoding="utf-8")
        code, output = self.run_sync()
        self.assertEqual(code, 1)
        self.assertNotIn("hidden-fork", output)
        self.assertFalse((self.root / "assets").exists())


if __name__ == "__main__":
    unittest.main()
