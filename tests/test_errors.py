from sherlog.errors import FrameworkError, ToolError


def test_error_types_are_distinct():
    # The eval relies on telling infra failures apart from tool failures the model should see.
    assert not issubclass(FrameworkError, ToolError)
    assert not issubclass(ToolError, FrameworkError)
    assert issubclass(FrameworkError, Exception)
    assert issubclass(ToolError, Exception)
