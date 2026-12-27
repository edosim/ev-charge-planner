from typing import Any

from schemas import ErrorMessage, ValidationErrorMessage

SCHEDULE_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {
        "model": ValidationErrorMessage,
        "description": (
            "Invalid parameters (`detail` is a list), or a deadline that is in the past, "
            "too soon, beyond the forecast, or doesn't exist when the clocks go forward "
            "(`detail` is a string)."
        ),
        "content": {
            "application/json": {
                "examples": {
                    "invalid_parameter": {
                        "summary": "Invalid or missing parameter",
                        "value": {
                            "detail": [
                                {
                                    "type": "missing",
                                    "loc": ["query", "deadline_date"],
                                    "msg": "Field required",
                                    "input": None,
                                }
                            ]
                        },
                    },
                    "deadline_problem": {
                        "summary": "Deadline problem",
                        "value": {"detail": "Deadline must be in the future."},
                    },
                },
            },
        },
    },
    503: {
        "model": ErrorMessage,
        "description": ("Carbon Intensity API unavailable, returned malformed data, or returned no forecast."),
        "content": {
            "application/json": {"example": {"detail": "Carbon Intensity API is unavailable"}},
        },
    },
}
