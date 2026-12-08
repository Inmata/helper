"""以 Windows CI 的离线发现入口执行测试，并核对指定覆盖。"""
import argparse
from collections import Counter
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def test_ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_ids(item)
        else:
            yield item.id()


class RequiredResults(unittest.TextTestResult):
    def __init__(self, *args):
        super().__init__(*args)
        self.passed = Counter()

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed[test.id()] += 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-directory", type=Path, default=ROOT / "tests")
    parser.add_argument("--required", type=Path, default=ROOT / "tests" / "offline-required.txt")
    args = parser.parse_args(argv)
    lines = args.required.read_text(encoding="utf-8").splitlines()
    required = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not required or len(set(required)) != len(required):
        parser.error("必跑清单必须非空且用例 ID 唯一")

    suite = unittest.defaultTestLoader.discover(str(args.start_directory))
    found = Counter(test_ids(suite))
    result = unittest.TextTestRunner(resultclass=RequiredResults).run(suite)
    invalid = [name for name in required if found[name] != 1 or result.passed[name] != 1]
    for name in invalid:
        print(f"必跑用例未通过门槛：{name}（收集 {found[name]}，通过 {result.passed[name]}）")
    print(f"必跑用例通过 {len(required) - len(invalid)}/{len(required)}")
    return int(bool(invalid or not result.wasSuccessful()))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
