from sherlog_evals.stats import BOOTSTRAP_RESAMPLES, bootstrap_ci


def test_resample_count_is_ten_thousand():
    assert BOOTSTRAP_RESAMPLES == 10_000


def test_ci_is_reproducible_and_brackets_the_mean():
    values = [0.2, 0.7, 0.7, 1.0, 0.35, 0.9, 0.5, 0.8]
    low, high = bootstrap_ci(values)
    assert bootstrap_ci(values) == (low, high)
    mean = sum(values) / len(values)
    assert low < mean < high
    assert min(values) <= low and high <= max(values)


def test_ci_does_not_depend_on_input_order():
    values = [0.2, 0.7, 1.0, 0.35, 0.9]
    assert bootstrap_ci(values) == bootstrap_ci(list(reversed(values)))


def test_constant_values_have_a_zero_width_ci():
    assert bootstrap_ci([0.7]) == (0.7, 0.7)
    assert bootstrap_ci([0.5, 0.5, 0.5]) == (0.5, 0.5)


def test_no_values_has_no_ci():
    assert bootstrap_ci([]) is None
