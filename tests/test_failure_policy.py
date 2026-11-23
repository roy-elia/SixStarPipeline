from services.failure_policy import render_failure_policy, scheduler_retry_delay


def test_dependency_failure_requires_repair_instead_of_retry() -> None:
    policy = render_failure_policy(
        failure_kind="render",
        message="Module not found: Can't resolve '@remotion/media'",
    )

    assert policy.code == "renderer_dependency_missing"
    assert policy.retry_same_work is False
    assert policy.operator_action is not None


def test_timeout_preserves_the_single_bounded_retry() -> None:
    policy = render_failure_policy(
        failure_kind="render",
        message="TimeoutError: render exceeded 1200 seconds",
    )

    assert policy.code == "renderer_timeout"
    assert policy.retry_same_work is True
    assert policy.retry_after_seconds == 60


def test_scheduler_pauses_operator_failures_and_backs_off_provider_outages() -> None:
    assert scheduler_retry_delay(
        "renderer_dependency_missing", base_seconds=900, maximum_seconds=7200
    ) == 7200
    assert scheduler_retry_delay(
        "renderer_provider_unavailable", base_seconds=900, maximum_seconds=7200
    ) == 1800
    assert scheduler_retry_delay(
        "render_output_rejected", base_seconds=900, maximum_seconds=7200
    ) == 900
