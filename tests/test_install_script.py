"""install.sh mustn't read the admin user's folders from your shell (you can't see into them)."""

import re
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parent.parent / "install.sh").read_text()


class InstallScriptTest(unittest.TestCase):
    def test_no_globs_or_tests_on_admin_folders_as_you(self):
        for folder in ("guide", "agents.d"):
            self.assertNotRegex(SCRIPT, r'\$SVC_ETC/' + re.escape(folder) + r'"?/\*',
                                f"a glob over {folder} expands in your shell")
            for line in SCRIPT.splitlines():
                if re.search(r'\[\[ .*-[fdr] "\$SVC_ETC/' + re.escape(folder), line):
                    self.fail(f"tests {folder} as you: {line.strip()}")

    def test_no_pipes_into_sudo_install(self):
        # Some sudo versions don't pass a pipe through as /dev/stdin ("install: No such file").
        self.assertNotIn("/dev/stdin", SCRIPT)

    def test_launcher_works_while_half_installed(self):
        self.assertIn('! -r "$SVC_ETC/config.toml"', SCRIPT)


if __name__ == "__main__":
    unittest.main()
