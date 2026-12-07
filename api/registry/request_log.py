from django.dispatch import receiver
from django_structlog.signals import bind_extra_request_finished_metadata


@receiver(bind_extra_request_finished_metadata)
def bind_api_key_and_rate_limit(request, log_kwargs, **kwargs):
    """
    Adds the API key prefix (never the key) and the rate limit that was applied
    to the request_finished line, so traffic can be counted per key and tier
    from the logs alone.
    """
    api_key = getattr(request, "api_key", None)
    if api_key is not None:
        log_kwargs["api_key_prefix"] = api_key.prefix
    rate_limit = getattr(request, "rate_limit", None)
    if rate_limit is not None:
        log_kwargs["rate_limit"] = rate_limit
        log_kwargs["rate_limit_tier"] = request.rate_limit_tier
