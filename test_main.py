import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import requests
import yaml

import main


class RuleConversionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.output = Path(self.directory.name)
        self.link = "https://example.test/custom-rules.txt"

    @staticmethod
    def compile_rule(args, check):
        assert check
        Path(args[4]).write_bytes(b"compiled")

    def read_rules(self):
        return json.loads((self.output / "custom-rules.json").read_text())["rules"]

    def test_yaml_cidr_aliases(self):
        payload = {
            "payload": [
                "IP-CIDR,192.0.2.0/24,no-resolve",
                "ip-cidr,198.51.100.0/24,no-resolve",
                "IP-CIDR6,2403:300:a42::/48,no-resolve",
                "IP6-CIDR,2001:db8::/32,no-resolve",
                "SRC-IP-CIDR,10.0.0.0/8,no-resolve",
            ]
        }
        with patch.object(main, "read_yaml_from_url", return_value=payload), \
             patch.object(main.subprocess, "run", side_effect=self.compile_rule):
            main.parse_list_file(self.link, str(self.output))

        rules = {key: value for rule in self.read_rules() for key, value in rule.items()}
        self.assertEqual(set(rules["ip_cidr"]), {
            "192.0.2.0/24", "198.51.100.0/24", "2403:300:a42::/48", "2001:db8::/32"
        })
        self.assertEqual(rules["source_ip_cidr"], ["10.0.0.0/8"])
        self.assertEqual((self.output / "custom-rules.srs").read_bytes(), b"compiled")

    def test_csv_cidr_options(self):
        frame = pd.DataFrame(
            [["IP6-CIDR", "2403:300:a42::/48", "no-resolve", None, None]],
            columns=["pattern", "address", "other", "other2", "other3"],
        )
        with patch.object(main, "read_yaml_from_url", side_effect=yaml.YAMLError("not YAML")), \
             patch.object(main.pd, "read_csv", return_value=frame), \
             patch.object(main.subprocess, "run", side_effect=self.compile_rule):
            main.parse_list_file(self.link, str(self.output))
        self.assertEqual(self.read_rules(), [{"ip_cidr": ["2403:300:a42::/48"]}])

    def test_domain_aliases_ignore_trailing_policy_fields(self):
        payload = {
            "payload": [
                "DOMAIN,exact.example,PROXY",
                "HOST,host.example,DIRECT",
                "host,lower.example,PROXY,extra",
                "DOMAIN-SUFFIX,suffix.example,PROXY",
                "HOST-SUFFIX,host-suffix.example,DIRECT",
                "DOMAIN-KEYWORD,keyword,PROXY",
                "HOST-KEYWORD,hostkeyword,DIRECT",
                "host-keyword,lowerkeyword,PROXY",
                r"DOMAIN-REGEX,^test[0-9]{1,3}\.example$",
            ]
        }
        with patch.object(main, "read_yaml_from_url", return_value=payload), \
             patch.object(main.subprocess, "run", side_effect=self.compile_rule):
            main.parse_list_file(self.link, str(self.output))

        rules = {key: value for rule in self.read_rules() for key, value in rule.items()}
        self.assertEqual(set(rules["domain"]), {"exact.example", "host.example", "lower.example"})
        self.assertEqual(set(rules["domain_suffix"]), {"suffix.example", "host-suffix.example"})
        self.assertEqual(set(rules["domain_keyword"]), {"keyword", "hostkeyword", "lowerkeyword"})
        self.assertEqual(rules["domain_regex"], [r"^test[0-9]{1,3}\.example$"])

    def test_csv_domain_alias_ignores_trailing_policy(self):
        frame = pd.DataFrame(
            [["HOST-SUFFIX", "suffix.example", "PROXY", None, None]],
            columns=["pattern", "address", "other", "other2", "other3"],
        )
        with patch.object(main, "read_yaml_from_url", side_effect=yaml.YAMLError("not YAML")), \
             patch.object(main.pd, "read_csv", return_value=frame), \
             patch.object(main.subprocess, "run", side_effect=self.compile_rule):
            main.parse_list_file(self.link, str(self.output))
        self.assertEqual(self.read_rules(), [{"domain_suffix": ["suffix.example"]}])

    def test_actual_custom_rule_suffixes(self):
        payload = yaml.safe_load(Path("custom-rules.txt").read_text())
        with patch.object(main, "read_yaml_from_url", return_value=payload), \
             patch.object(main.subprocess, "run", side_effect=self.compile_rule):
            main.parse_list_file(self.link, str(self.output))
        rules = {key: value for rule in self.read_rules() for key, value in rule.items()}
        suffixes = rules["domain_suffix"]
        self.assertIn("omarchy.org", suffixes)
        self.assertIn("archlinuxarm.org", suffixes)
        self.assertFalse(any("," in suffix for suffix in suffixes))

    def test_download_errors_are_not_retried_as_csv(self):
        with patch.object(main.requests, "get", side_effect=requests.ConnectionError("offline")), \
             patch.object(main.pd, "read_csv") as csv, \
             patch.object(main.subprocess, "run") as compiler:
            with self.assertRaisesRegex(RuntimeError, "Failed to convert"):
                main.parse_list_file(self.link, str(self.output))
        csv.assert_not_called()
        compiler.assert_not_called()

    def test_compiler_failure_preserves_existing_outputs(self):
        json_path = self.output / "custom-rules.json"
        srs_path = self.output / "custom-rules.srs"
        json_path.write_text("old json")
        srs_path.write_bytes(b"old srs")
        with patch.object(main, "read_yaml_from_url", return_value={"payload": ["DOMAIN,example.test"]}), \
             patch.object(main.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "sing-box")):
            with self.assertRaisesRegex(RuntimeError, "Failed to convert"):
                main.parse_list_file(self.link, str(self.output))
        self.assertEqual(json_path.read_text(), "old json")
        self.assertEqual(srs_path.read_bytes(), b"old srs")

    def test_invalid_rules_and_missing_compiler_output_fail(self):
        for rule in ("IP-CIDR6,2403:300:a42::/bad,no-resolve",
                     "IP-CIDR,192.0.2.0/24,unknown-option"):
            with self.subTest(rule=rule), \
                 patch.object(main, "read_yaml_from_url", return_value={"payload": [rule]}), \
                 patch.object(main.subprocess, "run") as compiler:
                with self.assertRaisesRegex(RuntimeError, "Failed to convert"):
                    main.parse_list_file(self.link, str(self.output))
                compiler.assert_not_called()
        with patch.object(main, "read_yaml_from_url", return_value={"payload": ["DOMAIN,example.test"]}), \
             patch.object(main.subprocess, "run"):
            with self.assertRaisesRegex(RuntimeError, "Failed to convert"):
                main.parse_list_file(self.link, str(self.output))
        self.assertFalse((self.output / "custom-rules.json").exists())
        self.assertFalse((self.output / "custom-rules.srs").exists())

    def test_workflow_stops_before_copy_when_generation_fails(self):
        workflow = yaml.safe_load(Path(".github/workflows/sync.yml").read_text())
        steps = workflow["jobs"]["build"]["steps"]
        generate = next(step for step in steps if step.get("name") == "Run script")
        upload = next(step for step in steps if step.get("name") == "Upload generated rules to MinIO")
        self.assertNotIn("if", upload)
        self.assertIn('"$RUNNER_TEMP/generated-rules/"', upload["run"])
        runner_temp = self.output / "runner"
        runner_temp.mkdir()
        bin_dir = self.output / "bin"
        bin_dir.mkdir()
        python = bin_dir / "python"
        python.write_text("#!/bin/sh\nexit 1\n")
        python.chmod(0o755)
        old_output = self.output / "custom-rules.srs"
        old_output.write_bytes(b"old srs")
        result = subprocess.run(
            ["bash", "-e", "-c", generate["run"]], cwd=self.output,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNNER_TEMP": str(runner_temp),
                 "HOME": str(self.output)},
            capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(old_output.read_bytes(), b"old srs")


if __name__ == "__main__":
    unittest.main()
