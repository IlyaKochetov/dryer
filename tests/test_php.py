import pytest

from dryer.discover import is_test_file, language_of
from dryer.extract import entries_in_source
from dryer.scan import find_duplicates
from dryer.shape import jaccard


def entries(source):
    result, warning = entries_in_source("php", "<?php\n" + source, "a.module", "a.module")
    assert warning is None
    return result


@pytest.mark.parametrize("ext", ["php", "module", "install", "theme", "engine", "profile", "inc"])
def test_php_and_drupal_discovery(ext):
    assert language_of("demo." + ext) == "php"
    assert is_test_file("ExampleTest.php")
    assert is_test_file("ExampleTests.php")
    assert not is_test_file("Example.php")


def test_drupal_hooks_ignore_names_comments_and_values():
    pair, = find_duplicates(entries("""function demo_form_alter(&$form, $state) {
        $items = load_items($state);
        $form['items'] = array_filter($items);
        return $form;
    }
    function other_form_alter(&$data, $context) {
        $values = load_items /* comment */ ($context);
        $data["values"] = array_filter($values);
        return $data;
    }"""), 1.0)
    assert (pair.left.start_line, pair.left.end_line) == (2, 6)
    assert (pair.right.start_line, pair.right.end_line) == (7, 11)


def test_methods_constructors_and_nested_callbacks():
    result = entries(r"""namespace Drupal\demo;
    interface Contract { public function get(); }
    abstract class Example {
        abstract function missing();
        public function __construct(private Foo $foo) {}
        public function get() {
            $filter = fn($x) => $x > 0;
            return array_map(function ($x) { return trim($x); }, $this->items);
        }
    }
    trait Helper { function help() { return 1; } }
    enum Status { case Ready; public function active() { return true; } }
    """)
    assert [entry.start_line for entry in result] == [6, 7, 12, 13]
    assert '"trim"' in result[1].fingerprints


@pytest.mark.parametrize(("a", "b"), [
    ("foo($x)", "bar($x)"),
    (r"\App\foo($x)", r"\App\bar($x)"),
    ("$x->load()", "$x->save()"),
    ("$x?->load()", "$x?->save()"),
    ("Foo::load($x)", "Foo::save($x)"),
    ("new Foo($x)", "new Bar($x)"),
    ("$x . $y", "$x + $y"),
    ("$x ?? $y", "$x ?: $y"),
    ('"Hello $x"', '"Hello"'),
])
def test_php_preserves_calls_operators_and_interpolation(a, b):
    left, right = entries(f"function a($x) {{ return {a}; }}\nfunction b($x) {{ return {b}; }}")
    assert jaccard(left.fingerprints, right.fingerprints) < 1.0


def test_renamed_fields_and_match_arms():
    a, b = entries("""class A {
        public function data($v) { return match ($v) { 1 => $this->x->get(1), default => false }; }
        public function other($s) { return match ($s) { 2 => $this->y->get(5), default => true }; }
    }""")
    assert a.fingerprints == b.fingerprints
