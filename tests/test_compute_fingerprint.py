import pytest

from app.utils.fingerprint import compute_fingerprint, compute_recurrence_fingerprint


def test_cf():

    service_name = "payment-service"
    error_type = "NullPointerException"
    endpoint = "/api/v1/payments"

    result1 = compute_fingerprint(service_name, error_type, endpoint)
    result2 = compute_fingerprint(service_name, error_type, endpoint)

    assert result1 == result2


def test_cf_handle_none():
    result = compute_fingerprint(None, None, None)
    assert isinstance(result, str)
    assert len(result) == 16


def test_cf_handle_diff_values():

    result1 = compute_fingerprint(
        "payment-service", "NullPointerException", "/api/v1/payments"
    )
    result2 = compute_fingerprint("product-service", "TimeoutError", "/api/v1/product")

    assert result1 != result2


def test_compute_fingerprint_case_insensitive():
    result1 = compute_fingerprint("payment-service", "timeouterror", "/api/pay")
    result2 = compute_fingerprint("PAYMENT-SERVICE", "TIMEOUTERROR", "/API/PAY")

    assert result1 == result2


def test_cf_handle_empty_strings():
    result = compute_fingerprint("", "", "")
    assert isinstance(result, str)
    assert len(result) == 16


def test_cf_whitespace_sensitivity():
    result1 = compute_fingerprint("payment-service", "TimeoutError", "/api/pay")
    result2 = compute_fingerprint("payment-service ", "TimeoutError", "/api/pay")

    assert result1 != result2


def test_cf_argument_order_matters():
    result1 = compute_fingerprint("payment-service", "TimeoutError", "/api/pay")
    result2 = compute_fingerprint("TimeoutError", "payment-service", "/api/pay")
    assert result1 != result2


def test_cf_output_format():
    result = compute_fingerprint(
        "payment-service", "NullPointerException", "/api/v1/payments"
    )
    assert len(result) == 16
    assert all(c in "0123456789abcdef" for c in result)


def recurrence_key(**overrides):
    fields = {
        "service_name": "checkout-v2",
        "environment": "prod-us",
        "error_type": "TimeoutError",
        "endpoint": "/api/v1/orders/123",
        "stack_trace": "at app.checkout.OrderService.pay(OrderService.java:27)",
    }
    return compute_recurrence_fingerprint(**(fields | overrides))


def test_recurrence_normalizes_route_parameters_and_frames():
    expected = recurrence_key()
    assert expected is not None
    assert len(expected) == 64
    assert expected == recurrence_key(
        service_name=" Checkout-V2 ",
        environment=" PROD-US ",
        error_type=" timeouterror ",
        endpoint="/api/v1/orders/456?request_id=other",
        stack_trace=(
            "at java.util.concurrent.FutureTask.run(FutureTask.java:2)\n"
            "at app.checkout.OrderService.pay(OrderService.java:99)"
        ),
    )
    assert expected == recurrence_key(endpoint="/api/v1/orders/{order_id}")
    assert expected == recurrence_key(
        endpoint="/api/v1/orders/9d240d09-c2c1-4aa8-a767-bba4d8a646e2"
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"service_name": "checkout-v3"},
        {"environment": "stage-us"},
        {"error_type": "ConnectionError"},
        {"endpoint": "/api/v2/orders/123"},
        {"endpoint": "/api/v1/orders/recent"},
        {"endpoint": "/api/v1/orders/Recent"},
        {"stack_trace": "at app.checkout.OrderService.refund(OrderService.java:27)"},
    ],
)
def test_recurrence_keeps_distinguishing_fields(changed):
    assert recurrence_key(**changed) != recurrence_key()


def test_recurrence_keeps_literal_numeric_versions_and_route_case():
    assert recurrence_key(endpoint="/api/1/orders/123") != recurrence_key(
        endpoint="/api/2/orders/456"
    )
    assert recurrence_key(endpoint="/api/v1/orders/recent") != recurrence_key(
        endpoint="/api/v1/orders/Recent"
    )
    assert recurrence_key(endpoint="/reports/2025/{id}") != recurrence_key(
        endpoint="/reports/2026/{id}"
    )


@pytest.mark.parametrize(
    "missing",
    [
        {"service_name": "UNKNOWN"},
        {"environment": None},
        {"error_type": " n/a "},
        {"endpoint": None, "stack_trace": "no stack trace"},
        {"endpoint": None, "stack_trace": "frame=unknown"},
        {"endpoint": "/{id}", "stack_trace": "at java.lang.Thread.run(Thread.java:1)"},
    ],
)
def test_recurrence_requires_enough_evidence(missing):
    assert recurrence_key(**missing) is None


def test_recurrence_can_use_a_route_or_top_application_frame():
    assert recurrence_key(stack_trace=None) is not None
    assert recurrence_key(endpoint=None) is not None
    first = (
        '  File "/srv/checkout/app/router.py", line 10, in dispatch\n'
        '  File "/srv/checkout/app/payment.py", line 28, in charge\n'
        '  File "/venv/lib/python3.11/site-packages/client.py", line 7, in send\n'
        '  File "/usr/local/lib/python3.11/socket.py", line 9, in write'
    )
    later = '  File "/tmp/service/app/payment.py", line 89, in charge'
    assert recurrence_key(endpoint=None, stack_trace=first) == recurrence_key(
        endpoint=None, stack_trace=later
    )
    assert (
        recurrence_key(
            stack_trace="TimeoutError at app.checkout.OrderService.pay(OrderService.java:72)"
        )
        == recurrence_key()
    )
