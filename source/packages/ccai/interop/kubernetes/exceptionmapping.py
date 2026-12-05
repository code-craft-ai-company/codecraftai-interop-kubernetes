"""
    .. module:: exceptionmapping
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Provides the :func:`reclassify_api_exception` helper which
        translates an API-server error response (the REST client's
        ``KubernetesApiRequestError``, or an SDK-style ``ApiException``)
        into the ccai typed exception hierarchy.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2025, Code Craft AI LLC"
__credits__ = []


import os

from ccai.restclient.kubernetes.kubernetesapierror import (
    KubernetesApiRequestError,
)

from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesApiError,
    KubernetesConflictError,
    KubernetesForbiddenError,
    KubernetesResourceNotFoundError,
    KubernetesUnauthorizedError,
)


STATUS_TO_EXCEPTION = {
    401: KubernetesUnauthorizedError,
    403: KubernetesForbiddenError,
    404: KubernetesResourceNotFoundError,
    409: KubernetesConflictError,
}


def is_api_exception(error: BaseException) -> bool:
    """
        Decide whether ``error`` is an API-server error response and is
        therefore safe to reclassify into the ccai typed exception
        hierarchy.

        Anything else — ``SemanticError``, ``TypeError``, ``ValueError`` and
        other programming-defect errors — must NOT be reclassified; it has
        to bubble untouched so callers and the audit can see the real fault.

        The error the REST client raises for a non-success status,
        :class:`ccai.restclient.kubernetes.kubernetesapierror.KubernetesApiRequestError`,
        is recognised by type. The structural check is kept for the
        ``kubernetes`` SDK ``ApiException`` and for test doubles that mimic
        it: a class name ending in ``ApiException`` together with the
        ``status`` attribute it always carries.

        :param error: The caught exception instance to classify.

        :returns: ``True`` when ``error`` is an API-server error response.
    """
    if isinstance(error, KubernetesApiRequestError):
        rtnval = True
        return rtnval

    type_name = type(error).__name__
    is_named_api_exception = type_name.endswith("ApiException")
    has_status_attribute = hasattr(error, "status")

    rtnval = is_named_api_exception and has_status_attribute
    return rtnval


def reclassify_api_exception(api_exception: Exception) -> KubernetesApiError:
    """
        Translate a ``kubernetes`` SDK ``ApiException`` into the matching
        ccai typed exception so callers never have to inspect HTTP
        status codes.

        :param api_exception: The SDK ``ApiException`` instance to translate.

        :returns: A :class:`KubernetesApiError` (or one of its subclasses)
            that should be raised ``from api_exception`` by the caller.
    """
    status_code = getattr(api_exception, "status", None)

    if status_code is None:
        status_code = 0

    detail = getattr(api_exception, "reason", None)

    if detail is None:
        detail = str(api_exception)

    body = getattr(api_exception, "body", None)

    err_msg_lines = ["Kubernetes API request failed."]
    err_msg_lines.append("STATUS: {}".format(status_code))
    err_msg_lines.append("REASON: {}".format(detail))

    if body is not None:
        err_msg_lines.append("BODY:")
        err_msg_lines.append("    {}".format(body))

    err_msg = os.linesep.join(err_msg_lines)

    exception_type = STATUS_TO_EXCEPTION.get(status_code, KubernetesApiError)

    reclassified = exception_type(
        err_msg,
        status_code=status_code,
        detail=str(detail),
    )

    return reclassified


__all__ = ["is_api_exception", "reclassify_api_exception", "STATUS_TO_EXCEPTION"]
