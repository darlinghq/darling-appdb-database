"""Tests for validate_pr.py. Each test builds a throwaway git repo (a "base"
with pearCalc and one category) and a PR commit on top, like GitHub's
refs/pull/N/head, then evaluates it."""
import datetime
import json
import os
import subprocess
import tempfile
import unittest

import validate_pr as v

NOW = datetime.datetime(2026, 11, 13, tzinfo=datetime.timezone.utc)
OLD = NOW - datetime.timedelta(days=400)
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32
JPG = b"\xff\xd8\xff\xe0" + b"\0" * 32
GOOD = dict(merged_prs=2, created_at=OLD, open_prs=1)
SW = "data/software/n/ne/newapp"
PC = "data/software/p/pe/pearcalc"
WL = "data/wishlist/w/wi/wishapp"


def j(obj):
    return json.dumps(obj, indent="\t").encode()


BASE = {
    "data/categories/productivity.json": j({"name": {"en": "Productivity"}}),
    WL + "/index.json": j({"name": "Wish App", "description": "d", "links": {"homepage": "https://example.com"}}),
    WL + "/votes.txt": b"a\nb\n",
    PC + "/index.json": j({"name": "pearCalc", "links": {"product": "http://www.pearworks.com/"},
                           "cpu": ["x86-64"], "free": True, "categories": ["productivity"]}),
    PC + "/versions/0.6.5a/index.json": j({"version": "0.6.5a", "download": "http://www.pearworks.com/a.zip", "issues": [724]}),
    PC + "/versions/0.6.5a/reports/0001.json": j({"status": "garbage", "description": "Doesn't start"}),
}


def new_software(name="newapp", **over):
    d = {"name": name, "links": {"product": "https://example.com"}, "cpu": ["x86-64"],
         "free": True, "categories": ["productivity"]}
    d.update(over)
    return j(d)


def new_wishlist(**over):
    d = {"name": "Wish App", "description": "I would like this", "links": {"homepage": "https://example.com"}}
    d.update(over)
    return j(d)


def new_version(ver="1.1", **over):
    d = {"version": ver, "download": "https://example.com/1.1.zip", "issues": None}  # the backend writes issues: null
    d.update(over)
    return j(d)


def new_report(shots=None, **over):
    d = {"status": "gold", "description": "works"}
    if shots is not None:
        d["screenshots"] = shots
    d.update(over)
    return j(d)


class Repo:
    def __init__(self, test):
        self.dir = tempfile.mkdtemp()
        test.addCleanup(lambda: subprocess.run(["rm", "-rf", self.dir]))
        self.git("init", "-q", "-b", "master")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.write(BASE)
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.dir, check=True, capture_output=True).stdout.decode().strip()

    def write(self, files):
        for path, content in files.items():
            full = os.path.join(self.dir, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "wb") as f:
                f.write(content)

    def commit(self, msg):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")

    def index(self, path, content, mode):
        """Stage a blob straight into the index (bypasses the working tree, so
        case-insensitive filesystems cannot merge e.g. P/ and p/)."""
        sha = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.dir, input=content,
                             check=True, capture_output=True).stdout.decode().strip()
        self.git("update-index", "--add", "--cacheinfo", "%s,%s,%s" % (mode, sha, path))

    def pr(self, files=None, delete=(), symlinks=None):
        self.git("checkout", "-q", "-b", "pr", self.base)
        for path, content in (files or {}).items():
            self.index(path, content, "100644")
        for path in delete:
            self.git("rm", "-q", "--cached", path)
        for path, target in (symlinks or {}).items():
            self.index(path, target.encode(), "120000")
        self.git("commit", "-q", "--allow-empty", "-m", "pr")
        return self.git("rev-parse", "HEAD")


class ValidatePR(unittest.TestCase):
    def evaluate(self, files=None, facts=None, **kw):
        repo = Repo(self)
        head = repo.pr(files, **kw)
        return v.evaluate(repo.dir, repo.base, head, facts or GOOD, now=NOW)

    def assertValid(self, r):
        self.assertEqual(r.errors, [], r.errors)

    def assertError(self, r, text):
        self.assertTrue(any(text in e for e in r.errors), "no error containing %r in %s" % (text, r.errors))

    def assertReason(self, r, text):
        self.assertEqual(r.errors, [], r.errors)
        self.assertTrue(any(text in x for x in r.reasons), "no reason containing %r in %s" % (text, r.reasons))
        self.assertFalse(r.eligible)

    # --- happy paths --------------------------------------------------

    def test_report_with_screenshot_for_existing_version_is_eligible(self):
        base = PC + "/versions/0.6.5a/reports"
        r = self.evaluate({base + "/ab12cd34.json": new_report(["screenshot-0.png"]), base + "/ab12cd34/screenshot-0.png": PNG})
        self.assertValid(r)
        self.assertEqual(r.reasons, [])
        self.assertTrue(r.eligible)

    def test_bundle_of_new_software_version_and_report_validates(self):
        files = {SW + "/index.json": new_software(), SW + "/versions/1.1/index.json": new_version(),
                 SW + "/versions/1.1/reports/ab12cd34.json": new_report(["screenshot-0.jpg"]),
                 SW + "/versions/1.1/reports/ab12cd34/screenshot-0.jpg": JPG}
        r = self.evaluate(files)
        self.assertValid(r)
        self.assertTrue(r.eligible)

    # --- trust: software/versions carry links ---------------------------

    def test_first_time_author_adding_software_needs_review_but_is_valid(self):
        r = self.evaluate({SW + "/index.json": new_software()}, dict(GOOD, merged_prs=0))
        self.assertReason(r, "earlier merged")

    def test_first_time_author_report_only_is_still_eligible(self):
        base = PC + "/versions/0.6.5a/reports"
        r = self.evaluate({base + "/ab12cd34.json": new_report()}, dict(GOOD, merged_prs=0))
        self.assertTrue(r.eligible, r.reasons)

    def test_non_https_or_odd_links_need_review(self):
        for bad in ["http://example.com/a.zip", "https://192.168.1.5/a.zip", "https://bit.ly/abc", "https://user@example.com/a.zip", "https://localhost/a.zip"]:
            r = self.evaluate({SW + "/index.json": new_software(), SW + "/versions/1.1/index.json": new_version(download=bad)})
            self.assertReason(r, "link")

    def test_non_http_scheme_is_an_error(self):
        r = self.evaluate({SW + "/index.json": new_software(links={"product": "javascript:alert(1)"})})
        self.assertError(r, "links")

    # --- spam limits -----------------------------------------------------

    def test_new_account_needs_review(self):
        base = PC + "/versions/0.6.5a/reports"
        r = self.evaluate({base + "/ab12cd34.json": new_report()}, dict(GOOD, created_at=NOW - datetime.timedelta(days=2)))
        self.assertReason(r, "account")

    def test_many_open_prs_need_review(self):
        base = PC + "/versions/0.6.5a/reports"
        r = self.evaluate({base + "/ab12cd34.json": new_report()}, dict(GOOD, open_prs=9))
        self.assertReason(r, "open pull requests")

    # --- shape: valid but not for auto-merge -----------------------------

    def test_modifying_an_existing_file_needs_review(self):
        r = self.evaluate({PC + "/index.json": new_software("pearCalc")})
        self.assertReason(r, "modif")

    def test_deleting_a_file_needs_review(self):
        r = self.evaluate(delete=[PC + "/versions/0.6.5a/reports/0001.json"])
        self.assertReason(r, "modif")

    def test_files_outside_the_data_layout_need_review_not_an_error(self):
        r = self.evaluate({".github/workflows/evil.yml": b"on: push"})
        self.assertReason(r, "outside")

    def test_two_software_in_one_pr_need_review(self):
        other = "data/software/o/ot/other"
        r = self.evaluate({SW + "/index.json": new_software(), other + "/index.json": new_software("other")})
        self.assertReason(r, "more than one software")

    def test_too_many_files_need_review(self):
        base = PC + "/versions/0.6.5a/reports"
        files = {"%s/%08x.json" % (base, i): new_report() for i in range(v.MAX_FILES + 1)}
        self.assertReason(self.evaluate(files), "files")

    # --- malformed submissions are hard errors ---------------------------

    def test_invalid_json_is_an_error(self):
        self.assertError(self.evaluate({SW + "/index.json": b"{not json"}), "JSON")

    def test_name_must_match_directory(self):
        self.assertError(self.evaluate({SW + "/index.json": new_software("otherapp")}), "name")

    def test_display_name_may_add_spaces_and_punctuation(self):
        self.assertValid(self.evaluate({SW + "/index.json": new_software("new app")}))
        self.assertValid(self.evaluate({SW + "/index.json": new_software("new·app!")}))

    def test_display_name_must_reduce_to_the_directory_name(self):
        self.assertError(self.evaluate({SW + "/index.json": new_software("New App")}), "name")
        self.assertError(self.evaluate({SW + "/index.json": new_software("new app 2")}), "name")

    def test_display_name_spacing_and_length(self):
        for bad in ("", " newapp", "newapp ", "new  app", "new\tapp", "new\napp", "newapp" + "!" * 100):
            self.assertError(self.evaluate({SW + "/index.json": new_software(bad)}), "name")

    def test_wrong_shard_directory_is_an_error(self):
        self.assertError(self.evaluate({"data/software/x/yy/newapp/index.json": new_software()}), "shard")

    def test_name_differing_only_by_case_from_existing_is_an_error(self):
        self.assertError(self.evaluate({"data/software/P/Pe/PearCalc/index.json": new_software("PearCalc")}), "case")

    def test_unknown_category_and_cpu_are_errors(self):
        self.assertError(self.evaluate({SW + "/index.json": new_software(categories=["nope"])}), "categor")
        self.assertError(self.evaluate({SW + "/index.json": new_software(cpu=["z80"])}), "cpu")

    def test_every_known_cpu_is_accepted(self):
        self.assertValid(self.evaluate({SW + "/index.json": new_software(cpu=["x86-64", "i386", "arm64", "ppc", "68k/ppc", "65c816"])}))

    def test_cpu_must_be_a_list_of_known_names(self):
        for bad in ("x86-64", ["x86_64"], ["ppc", 1], ["ppc", None], {"x86-64": True}):
            self.assertError(self.evaluate({SW + "/index.json": new_software(cpu=bad)}), "cpu")

    def test_unknown_keys_are_errors(self):
        self.assertError(self.evaluate({SW + "/index.json": new_software(admin=True)}), "unknown")

    def test_version_for_unknown_software_is_an_error(self):
        self.assertError(self.evaluate({SW + "/versions/1.1/index.json": new_version()}), "does not exist")

    def test_report_for_unknown_version_is_an_error(self):
        self.assertError(self.evaluate({PC + "/versions/9.9/reports/ab12cd34.json": new_report()}), "does not exist")

    def test_version_field_must_match_directory(self):
        self.assertError(self.evaluate({SW + "/index.json": new_software(), SW + "/versions/1.1/index.json": new_version("2.0")}), "version")

    def test_version_may_be_display_text_stored_under_its_directory(self):
        self.assertValid(self.evaluate({SW + "/index.json": new_software(), SW + "/versions/1.0_build_5/index.json": new_version("1.0 (build 5)")}))
        self.assertError(self.evaluate({SW + "/index.json": new_software(), SW + "/versions/1.0build5/index.json": new_version("1.0 (build 5)")}), "1.0_build_5")

    def test_version_spacing_and_length(self):
        for bad in ("1.0 ", "1.0  b", "1.0\tb", "1" * (v.MAX_VERSION + 1)):
            d = v.version_directory(bad) or "x"
            self.assertError(self.evaluate({SW + "/index.json": new_software(), SW + "/versions/%s/index.json" % d: new_version(bad)}), "version")

    def test_report_description_limits(self):
        path = PC + "/versions/0.6.5a/reports/abcdef01.json"
        # Counted in characters, not bytes.
        self.assertEqual(self.evaluate({path: new_report(description="\u00e9" * 20000)}).errors, [])
        self.assertError(self.evaluate({path: new_report(description="x" * 20001)}),
                         "description is too long (20001 characters, at most 20000)")
        self.assertError(self.evaluate({path: new_report(description=" \n")}), "description is required")

    def test_bad_report_status_and_empty_description_are_errors(self):
        base = PC + "/versions/0.6.5a/reports/ab12cd34.json"
        self.assertError(self.evaluate({base: new_report(status="shiny")}), "status")
        self.assertError(self.evaluate({base: new_report(description="")}), "description")

    def test_report_with_darling_and_failure_is_eligible(self):
        report = new_report(status="garbage", darling={"ref": "0123abc", "modified": True},
                            failure={"symbol": "_OBJC_CLASS_$_NSFoo", "framework": "AppKit", "signal": "SIGSEGV"})
        r = self.evaluate({PC + "/versions/0.6.5a/reports/ab12cd34.json": report})
        self.assertValid(r)
        self.assertTrue(r.eligible)

    def test_null_darling_and_failure_count_as_absent(self):
        report = new_report(darling=None, failure=None)
        self.assertValid(self.evaluate({PC + "/versions/0.6.5a/reports/ab12cd34.json": report}))

    def test_bad_darling_and_failure_are_errors(self):
        base = PC + "/versions/0.6.5a/reports/ab12cd34.json"
        r = self.evaluate({base: new_report(darling={"ref": "master"}, failure={"signal": "SIGFOO"})})
        self.assertError(r, base + ": darling.ref")
        self.assertError(r, base + ": failure.signal")

    def test_surrogates_in_any_string_are_errors(self):
        bad = "https://a.test/\ud800"
        report = PC + "/versions/0.6.5a/reports/ab12cd34.json"
        for files in ({SW + "/index.json": new_software(), SW + "/versions/1.1/index.json": new_version(download=bad)},
                      {report: new_report(description="works \udfff")},
                      {SW + "/index.json": new_software(links={"\ud800": "https://example.com"})}):
            with self.subTest(files=list(files)):
                r = self.evaluate(files)
                self.assertError(r, "unpaired surrogate")
                r.to_json().encode("utf-8")

    def test_report_referencing_a_missing_screenshot_is_an_error(self):
        base = PC + "/versions/0.6.5a/reports/ab12cd34.json"
        self.assertError(self.evaluate({base: new_report(["screenshot-0.png"])}), "screenshot")

    def test_orphan_screenshot_is_an_error(self):
        base = PC + "/versions/0.6.5a/reports"
        self.assertError(self.evaluate({base + "/ab12cd34/screenshot-0.png": PNG}), "not referenced")

    def test_screenshot_must_be_a_real_small_image(self):
        base = PC + "/versions/0.6.5a/reports"
        rep = {base + "/ab12cd34.json": new_report(["screenshot-0.png"])}
        self.assertError(self.evaluate(dict(rep, **{base + "/ab12cd34/screenshot-0.png": b"<html>not an image</html>"})), "image")
        self.assertError(self.evaluate(dict(rep, **{base + "/ab12cd34/screenshot-0.png": PNG + b"\0" * (v.MAX_SCREENSHOT_BYTES + 1)})), "150")
        self.assertError(self.evaluate(dict(rep, **{base + "/ab12cd34/screenshot-0.png": JPG})), "image")  # JPEG bytes named .png

    def test_symlinks_are_errors(self):
        self.assertError(self.evaluate(symlinks={SW + "/index.json": "/etc/passwd"}), "regular file")

    # --- wishlist ---------------------------------------------------------

    def test_new_wishlist_entry_is_eligible(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/index.json": new_wishlist()})
        self.assertValid(r)
        self.assertEqual(r.reasons, [])
        self.assertTrue(r.eligible)

    def test_wishlist_votes_file_in_pr_is_error(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/votes.txt": b"x\n"})
        self.assertError(r, "votes are recorded by the wishlist app")
        self.assertFalse(r.valid)

    def test_wishlist_votes_file_modification_is_error(self):
        r = self.evaluate({WL + "/votes.txt": b"a\nb\nc\n"})
        self.assertError(r, "votes are recorded by the wishlist app")
        self.assertFalse(r.valid)

    def test_wishlist_votes_file_deletion_is_error(self):
        r = self.evaluate(delete=[WL + "/votes.txt"])
        self.assertError(r, "votes are recorded by the wishlist app")
        self.assertFalse(r.valid)

    def test_wishlist_unknown_key_is_error(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/index.json": new_wishlist(cpu=["x86-64"])})
        self.assertError(r, "unknown field")
        self.assertFalse(r.valid)

    def test_wishlist_categories_is_unknown_field_error(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/index.json": new_wishlist(categories=["productivity"])})
        self.assertError(r, "unknown field")
        self.assertFalse(r.valid)

    def test_wishlist_links_required_and_non_empty(self):
        path = "data/wishlist/n/ne/newwish/index.json"
        self.assertError(self.evaluate({path: new_wishlist(links={})}), "links")
        d = json.loads(new_wishlist())
        del d["links"]
        self.assertError(self.evaluate({path: j(d)}), "links")
        self.assertError(self.evaluate({path: new_wishlist(links=["https://example.com"])}), "links")

    def test_wishlist_bad_link_label_is_error(self):
        path = "data/wishlist/n/ne/newwish/index.json"
        for key in ["Home", "-a", "a b", "", "a" * 33]:
            r = self.evaluate({path: new_wishlist(links={key: "https://example.com"})})
            self.assertError(r, "link label")
            self.assertFalse(r.valid)

    def test_wishlist_valid_labelled_links_accepted(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/index.json":
                           new_wishlist(links={"homepage": "https://example.com", "source-code": "https://example.com/s", "a" * 32: "http://x.org"})})
        self.assertValid(r)

    def test_wishlist_wrong_shard_is_error(self):
        r = self.evaluate({"data/wishlist/x/xx/newwish/index.json": new_wishlist()})
        self.assertError(r, "wrong shard")
        self.assertFalse(r.valid)

    def test_wishlist_name_and_description_limits(self):
        path = "data/wishlist/n/ne/newwish/index.json"
        self.assertError(self.evaluate({path: new_wishlist(name="")}), "name")
        self.assertError(self.evaluate({path: new_wishlist(name="x" * 101)}), "name")
        self.assertError(self.evaluate({path: new_wishlist(description="x" * (v.WISHLIST_MAX_DESCRIPTION + 1))}), "description")

    def test_wishlist_bad_link_is_error(self):
        r = self.evaluate({"data/wishlist/n/ne/newwish/index.json": new_wishlist(links={"product": "javascript:alert(1)"})})
        self.assertError(r, "links.product")

    def test_wishlist_uppercase_or_dotted_directory_is_error(self):
        r = self.evaluate({"data/wishlist/F/Fo/Foo.Bar/index.json": new_wishlist()})
        self.assertFalse(r.valid)
        self.assertError(r, "wishlist directory name")

    def test_other_file_under_wishlist_still_needs_review(self):
        r = self.evaluate({"data/wishlist/README.md": b"notes\n"})
        self.assertReason(r, "outside the software data layout")

    def test_wishlist_lowercase_hyphenated_directory_is_valid(self):
        r = self.evaluate({"data/wishlist/f/fo/foo-bar/index.json": new_wishlist()})
        self.assertValid(r)
        self.assertTrue(r.eligible)

    def test_modifying_wishlist_index_needs_review_but_is_valid(self):
        r = self.evaluate({WL + "/index.json": new_wishlist()})
        self.assertReason(r, "modifies or deletes")


class Unit(unittest.TestCase):
    def assertAccepted(self, check, values):
        for value in values:
            with self.subTest(value=value):
                self.assertIsNone(check(value))

    def assertRejected(self, check, cases):
        for value, text in cases:
            with self.subTest(value=value):
                self.assertIn(text, check(value) or "")

    def test_echoed_text_drops_invisible_characters(self):
        for char in ("\u202e", "\u200b", "\ufeff", "\u2028", "\u2029", "\ud800"):
            with self.subTest(char=ascii(char)):
                self.assertEqual(v.clean("x" + char), "x")
        err = v.darling_error({"ref": "0123abc", "x\u202e": 1})
        self.assertNotIn("\u202e", v.Result(errors=[err]).markdown())

    def test_valid_darling_shapes(self):
        self.assertAccepted(v.darling_error, (
            {"ref": "0123abc"}, {"ref": "a" * 40}, {"ref": "v0.1.20260608"}, {"ref": "v0.1.20260222"},
            {"ref": "v1234.1234.1234567890"},
            {"ref": "0123abc", "modified": True}, {"ref": "0123abc", "modified": False}))

    def test_invalid_darling_shapes(self):
        ref = "darling.ref"
        self.assertRejected(v.darling_error, (
            ("0123abc", "object"), ([], "object"), ({}, ref), ({"modified": True}, ref),
            ({"ref": None}, ref), ({"ref": 1234567}, ref), ({"ref": "0123ab"}, ref), ({"ref": "a" * 41}, ref),
            ({"ref": "0123ABC"}, ref), ({"ref": "0123abc\n"}, ref), ({"ref": "0123abc/.."}, ref),
            ({"ref": "v1.2"}, ref), ({"ref": "1.2.3"}, ref), ({"ref": "v1.2.3-rc1"}, ref),
            ({"ref": "v\u0661.2.3"}, ref), ({"ref": "v12345.1.1"}, ref), ({"ref": "v1.12345.1"}, ref),
            ({"ref": "v0.1." + "1" * 11}, ref),
            ({"ref": "0123abc", "modified": 1}, "darling.modified"),
            ({"ref": "0123abc", "modified": "true"}, "darling.modified"),
            ({"ref": "0123abc", "modified": None}, "darling.modified"),
            ({"ref": "0123abc", "branch": "x"}, "unknown field(s): darling.branch")))

    def test_valid_failure_shapes(self):
        self.assertAccepted(v.failure_error, [
            {"symbol": "_OBJC_CLASS_$_NSFoo"}, {"symbol": "-[NSFoo bar:]"}, {"symbol": "x" * 300},
            {"framework": "Electron Framework"},
            {"framework": "AppKit"}, {"framework": "libc++.1.dylib"}, {"framework": "a" * 100},
            {"symbol": "_f", "framework": "AppKit", "signal": "SIGABRT"},
            ] + [{"signal": s} for s in ("SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGKILL", "SIGSEGV", "SIGSYS", "SIGTRAP")])

    def test_invalid_failure_shapes(self):
        symbol, framework, signal = "failure.symbol", "failure.framework", "failure.signal"
        self.assertRejected(v.failure_error, (
            ("SIGSEGV", "object"), ([], "object"), ({}, "empty"),
            ({"symbol": ""}, symbol), ({"symbol": None}, symbol), ({"symbol": 1}, symbol),
            ({"symbol": "x" * 301}, symbol), ({"symbol": "a`b"}, symbol), ({"symbol": "a\nb"}, symbol),
            ({"symbol": "a\tb"}, symbol), ({"symbol": "a\x00b"}, symbol), ({"symbol": "a\x7fb"}, symbol),
            ({"symbol": "a\x85b"}, symbol), ({"symbol": "a\u2028b"}, symbol), ({"symbol": "a\u2029b"}, symbol),
            ({"symbol": "a\u202eb"}, symbol), ({"symbol": "a\u200bb"}, symbol), ({"symbol": "\ufeffa"}, symbol),
            ({"symbol": "a\ud800"}, symbol), ({"symbol": "NSF\u043e\u043e"}, symbol), ({"symbol": "   "}, symbol),
            ({"symbol": " a"}, symbol), ({"symbol": "a "}, symbol), ({"symbol": "a  b"}, symbol),
            ({"framework": "App\u202eKit"}, framework), ({"framework": "App\u200bKit"}, framework),
            ({"framework": "\ufeffAppKit"}, framework), ({"framework": "AppKit\ud800"}, framework),
            ({"framework": "\u0410ppKit"}, framework), ({"framework": "   "}, framework),
            ({"framework": " AppKit"}, framework), ({"framework": "AppKit "}, framework),
            ({"framework": "App  Kit"}, framework), ({"framework": "a " * 50 + "a"}, framework),
            ({"framework": ""}, framework), ({"framework": None}, framework), ({"framework": 1}, framework),
            ({"framework": "a" * 101}, framework), ({"framework": ".hidden"}, framework),
            ({"framework": "A/B"}, framework), ({"framework": "App`Kit"}, framework),
            ({"framework": "AppKit\n"}, framework),
            ({"signal": "SIGFOO"}, signal), ({"signal": "sigsegv"}, signal), ({"signal": 11}, signal),
            ({"signal": ["SIGSEGV"]}, signal), ({"signal": None}, signal),
            ({"signal": "SIGSEGV", "address": "0"}, "unknown field(s): failure.address")))

    def test_result_json_has_the_fields_the_workflow_reads(self):
        out = json.loads(v.Result(errors=[], reasons=["r"]).to_json())
        self.assertEqual((out["valid"], out["eligible"]), (True, False))
        self.assertIn("markdown", out)


if __name__ == "__main__":
    unittest.main()
