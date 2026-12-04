from sherlog.errors import FrameworkError, ToolError


def test_error_types_are_distinct():
    # The eval relies on telling infra failures apart from tool failures the model should see.
    assert not issubclass(FrameworkError, ToolError)
    assert not issubclass(ToolError, FrameworkError)
    assert issubclass(FrameworkError, Exception)
    assert issubclass(ToolError, Exception)


def test_llm_framework_errors_are_framework_errors():
    from sherlog.errors import BudgetExceeded, CassetteDrift, CassetteMiss, LLMUnavailable, PromptTooLarge

    for error in (LLMUnavailable, CassetteMiss, CassetteDrift):
        assert issubclass(error, FrameworkError)
    # An oversized prompt is Sherlog's bug and a spent budget is the agent's own outcome: both must count
    # against the run, not be excluded from scoring as infrastructure failures.
    assert not issubclass(PromptTooLarge, FrameworkError)
    assert not issubclass(BudgetExceeded, FrameworkError)
    assert BudgetExceeded("tokens").limit == "tokens"
