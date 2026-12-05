"""
    .. module:: test_restclientcontract
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests that drive the workload primitives through the real
        :class:`KubernetesRestClient` (with a scripted session standing in
        for the API server), so the exception and object contract between
        the two packages is exercised with what the REST client really
        raises and returns.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json

from datetime import datetime, timezone

from ccai import testbase

from ccai.restclient.kubernetes.apiobject import wrap_api_value
from ccai.restclient.kubernetes.kubeconfigresolver import KubeConfigResolution
from ccai.restclient.kubernetes.kubernetesapierror import (
    KubernetesApiRequestError,
)
from ccai.restclient.kubernetes.kubernetesrestclient import KubernetesRestClient

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes
from ccai.interop.kubernetes.exceptionmapping import (
    is_api_exception,
    reclassify_api_exception,
)
from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesConflictError,
    KubernetesForbiddenError,
    KubernetesResourceNotFoundError,
)
from ccai.interop.kubernetes.kubernetesclient import KubernetesClient
from ccai.interop.kubernetes.specs.workloadspecs import (
    DeploymentSpec,
    StatefulSetSpec,
)
from ccai.interop.kubernetes.workload import (
    MANAGED_LABEL_KEY,
    MANAGED_LABEL_VALUE,
    SPEC_NAME_LABEL_KEY,
)
from ccai.interop.kubernetes.workload.deploymentprimitive import (
    _deployment_info_from_sdk,
)
from ccai.interop.kubernetes.workload.ingressprimitive import (
    _ingress_info_from_sdk,
)
from ccai.interop.kubernetes.workload.jobprimitive import _job_info_from_sdk
from ccai.interop.kubernetes.workload.pvcprimitive import _pvc_info_from_sdk
from ccai.interop.kubernetes.workload.serviceprimitive import (
    _service_info_from_sdk,
)
from ccai.interop.kubernetes.workload.statefulsetprimitive import (
    _statefulset_info_from_sdk,
)

from .fakeclient import build_fake_client


SERVER_URL = "https://k8s.example.test:6443"

JOB_PATH = "/apis/batch/v1/namespaces/default/jobs"
DEPLOYMENT_PATH = "/apis/apps/v1/namespaces/default/deployments"


class ScriptedResponse:
    """
        The part of a ``requests.Response`` the REST client reads.
    """

    def __init__(self, *, status_code, payload=None, reason=""):
        """
            Initialise a :class:`ScriptedResponse`.

            :param status_code: The HTTP status code.
            :param payload: The JSON body, or ``None`` for an empty body.
            :param reason: The HTTP reason phrase.

            :returns: ``None``
        """
        self.status_code = status_code
        self.reason = reason
        self.payload = payload
        self.text = ""
        if payload is not None:
            self.text = json.dumps(payload)
        return

    def json(self):
        """
            Decode the body.

            :returns: The JSON body.
            :raises: ValueError
        """
        if self.payload is None:
            raise ValueError("no body")
        return self.payload


class ScriptedSession:
    """
        Stands in for the ``requests.Session`` of a
        :class:`KubernetesRestClient`. Each ``(method, path)`` has a list
        of scripted answers; they are served in order and the last one
        repeats. A request with no script is answered ``404 NotFound`` in
        the API server's own ``Status`` shape.
    """

    def __init__(self):
        """
            Initialise an empty :class:`ScriptedSession`.

            :returns: ``None``
        """
        self.headers = {}
        self.verify = True
        self.cert = None
        self.scripts = {}
        self.requests = []
        return

    def script(self, *, method, path, status_code, payload=None):
        """
            Add one scripted answer for ``method`` on ``path``.

            :param method: The HTTP method.
            :param path: The API path.
            :param status_code: The HTTP status code to answer with.
            :param payload: The JSON body to answer with.

            :returns: ``None``
        """
        key = (method, path)
        if key not in self.scripts:
            self.scripts[key] = []
        self.scripts[key].append((status_code, payload))
        return

    def request(self, method, url, params=None, data=None, headers=None, timeout=None):
        """
            Record the request and serve its scripted answer.

            :param method: The HTTP method.
            :param url: The full request URL.
            :param params: The query parameters.
            :param data: The request body text.
            :param headers: The request headers.
            :param timeout: The request timeout.

            :returns: A :class:`ScriptedResponse`.
        """
        path = url[len(SERVER_URL):]
        self.requests.append({"method": method, "path": path, "data": data})

        key = (method, path)
        answers = self.scripts.get(key, None)
        if answers is None:
            not_found = {
                "kind": "Status",
                "apiVersion": "v1",
                "status": "Failure",
                "message": "the requested resource was not found",
                "reason": "NotFound",
                "code": 404,
            }
            response = ScriptedResponse(
                status_code=404, payload=not_found, reason="Not Found",
            )
            return response

        if len(answers) > 1:
            status_code, payload = answers.pop(0)
        else:
            status_code, payload = answers[0]

        response = ScriptedResponse(status_code=status_code, payload=payload)
        return response


def _build_rest_backed_client():
    """
        Build a :class:`KubernetesClient` on a real
        :class:`KubernetesRestClient` whose session is scripted.

        :returns: A ``(client, session)`` tuple.
    """
    session = ScriptedSession()
    resolution = KubeConfigResolution(server_url=SERVER_URL, token="t")
    rest_client = KubernetesRestClient(resolution=resolution, session=session)
    client = KubernetesClient(
        kubeconfig_dict={"_fake": True},
        api_client=rest_client,
    )
    return client, session


def _fast_aspects():
    """
        Build aspects with a near-zero poll interval for fast tests.

        :returns: An :class:`AspectsKubernetes` tuned for tests.
    """
    aspects = AspectsKubernetes(completion_timeout=5.0, poll_interval=0.0)
    return aspects


def _job_payload(*, status, completions=1, backoff_limit=0):
    """
        Build a ``batch/v1`` Job in the API server's wire shape.

        :param status: The ``status`` object.
        :param completions: ``spec.completions``.
        :param backoff_limit: ``spec.backoffLimit``.

        :returns: The Job dict.
    """
    payload = {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": "train",
            "namespace": "default",
            "labels": {MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE},
        },
        "spec": {
            "completions": completions,
            "parallelism": 1,
            "backoffLimit": backoff_limit,
        },
        "status": status,
    }
    return payload


# ----------------------------------------------------------------------
# The REST client's error is recognised (MYT-052)
# ----------------------------------------------------------------------


def test_is_api_exception_recognises_rest_client_error():
    """
        The error the REST client raises for a non-success status is an
        API exception and reclassifies by its status code.
    """
    error = KubernetesApiRequestError(
        "not found", status=404, reason="NotFound", body="{}",
    )
    testbase.assert_equal(is_api_exception(error), True)

    reclassified = reclassify_api_exception(error)
    testbase.assert_true(
        isinstance(reclassified, KubernetesResourceNotFoundError)
    )
    testbase.assert_equal(reclassified.status_code, 404)
    testbase.assert_equal(reclassified.detail, "NotFound")
    return


def test_is_api_exception_still_rejects_other_errors():
    """
        Programming-defect errors are still not API exceptions, even when
        they happen to carry a ``status`` attribute.
    """
    plain = TypeError("programming defect")
    testbase.assert_equal(is_api_exception(plain), False)

    with_status = RuntimeError("has a status")
    with_status.status = 404
    testbase.assert_equal(is_api_exception(with_status), False)
    return


def test_apply_creates_absent_deployment_through_rest_client():
    """
        apply of a Deployment that does not exist yet reads 404 and then
        creates it, instead of raising the REST client's error.
    """
    client, session = _build_rest_backed_client()
    created = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "web", "namespace": "default"},
        "spec": {"replicas": 1},
        "status": {},
    }
    session.script(
        method="POST", path=DEPLOYMENT_PATH, status_code=201, payload=created,
    )

    info = client.deployments.apply(spec=DeploymentSpec(name="web", image="nginx"))

    testbase.assert_equal(info.name, "web")
    methods = [request["method"] for request in session.requests]
    testbase.assert_equal(methods, ["GET", "POST"])
    testbase.assert_equal(session.requests[0]["path"], DEPLOYMENT_PATH + "/web")
    return


def test_delete_absent_job_through_rest_client_is_success():
    """
        delete of a Job that is not there returns without raising.
    """
    client, session = _build_rest_backed_client()

    client.jobs.delete(name="absent")

    testbase.assert_equal(len(session.requests), 1)
    testbase.assert_equal(session.requests[0]["method"], "DELETE")
    return


def test_get_absent_job_through_rest_client_raises_not_found():
    """
        get of a Job that is not there raises the typed not-found error.
    """
    client, session = _build_rest_backed_client()

    with testbase.raises(KubernetesResourceNotFoundError) as captured:
        client.jobs.get(name="absent")

    testbase.assert_equal(captured.exception.status_code, 404)
    return


def test_typed_errors_through_rest_client():
    """
        403 and 409 answers surface as the typed forbidden and conflict
        errors.
    """
    client, session = _build_rest_backed_client()
    forbidden = {"kind": "Status", "reason": "Forbidden", "code": 403}
    conflict = {"kind": "Status", "reason": "AlreadyExists", "code": 409}
    session.script(
        method="GET", path=JOB_PATH + "/secret", status_code=403,
        payload=forbidden,
    )
    session.script(
        method="GET", path=JOB_PATH + "/taken", status_code=409,
        payload=conflict,
    )

    with testbase.raises(KubernetesForbiddenError):
        client.jobs.get(name="secret")

    with testbase.raises(KubernetesConflictError):
        client.jobs.get(name="taken")
    return


def test_list_nodes_through_rest_client_reclassifies_forbidden():
    """
        list_nodes reclassifies the REST client's 403 as well.
    """
    client, session = _build_rest_backed_client()
    forbidden = {"kind": "Status", "reason": "Forbidden", "code": 403}
    session.script(
        method="GET", path="/api/v1/nodes", status_code=403, payload=forbidden,
    )

    with testbase.raises(KubernetesForbiddenError):
        client.list_nodes()
    return


# ----------------------------------------------------------------------
# DTOs are built from the API's wire names (MYT-053)
# ----------------------------------------------------------------------


def test_deployment_info_reads_wire_names():
    """
        Replica counts are read from the camelCase fields the API server
        sends, from an ApiObject and from a plain dict alike.
    """
    payload = {
        "metadata": {"name": "web", "namespace": "default", "labels": {"a": "b"}},
        "spec": {"replicas": 3},
        "status": {
            "availableReplicas": 3,
            "readyReplicas": 2,
            "updatedReplicas": 1,
        },
    }

    for deployment_object in (wrap_api_value(payload), payload):
        info = _deployment_info_from_sdk(deployment_object)
        testbase.assert_equal(info.replicas, 3)
        testbase.assert_equal(info.available_replicas, 3)
        testbase.assert_equal(info.ready_replicas, 2)
        testbase.assert_equal(info.updated_replicas, 1)
        testbase.assert_equal(info.labels, {"a": "b"})
    return


def test_statefulset_info_reads_wire_names():
    """
        StatefulSet replica counts are read from the wire fields.
    """
    payload = {
        "metadata": {"name": "db", "namespace": "default"},
        "spec": {"replicas": 2},
        "status": {"readyReplicas": 2, "currentReplicas": 1},
    }
    info = _statefulset_info_from_sdk(wrap_api_value(payload))
    testbase.assert_equal(info.replicas, 2)
    testbase.assert_equal(info.ready_replicas, 2)
    testbase.assert_equal(info.current_replicas, 1)
    return


def test_job_info_reads_times_from_wire_names():
    """
        Job start and completion times are read from ``startTime`` /
        ``completionTime`` and returned as datetimes.
    """
    status = {
        "succeeded": 1,
        "startTime": "2026-01-31T08:15:00Z",
        "completionTime": "2026-01-31T08:20:30Z",
        "conditions": [{"type": "Complete", "status": "True"}],
    }
    info = _job_info_from_sdk(wrap_api_value(_job_payload(status=status)))
    testbase.assert_equal(
        info.start_time,
        datetime(2026, 1, 31, 8, 15, 0, tzinfo=timezone.utc),
    )
    testbase.assert_equal(
        info.completion_time,
        datetime(2026, 1, 31, 8, 20, 30, tzinfo=timezone.utc),
    )
    return


def test_job_info_times_absent_are_none():
    """
        A Job that has not started reports no times.
    """
    info = _job_info_from_sdk(wrap_api_value(_job_payload(status={})))
    testbase.assert_true(info.start_time is None)
    testbase.assert_true(info.completion_time is None)
    return


def test_service_info_reads_cluster_ip():
    """
        The Service cluster IP is read from ``clusterIP``.
    """
    payload = {
        "metadata": {"name": "web", "namespace": "default"},
        "spec": {
            "type": "ClusterIP",
            "clusterIP": "10.96.0.17",
            "ports": [{"port": 80}, {"port": 443}],
        },
    }
    info = _service_info_from_sdk(wrap_api_value(payload))
    testbase.assert_equal(info.cluster_ip, "10.96.0.17")
    testbase.assert_equal(info.ports, [80, 443])
    return


def test_pvc_info_reads_storage_class_and_capacity():
    """
        The PVC storage class is read from ``storageClassName`` and the
        capacity from ``status.capacity.storage``.
    """
    payload = {
        "metadata": {"name": "data", "namespace": "default"},
        "spec": {"storageClassName": "fast-ssd"},
        "status": {"phase": "Bound", "capacity": {"storage": "50Gi"}},
    }
    info = _pvc_info_from_sdk(wrap_api_value(payload))
    testbase.assert_equal(info.storage_class, "fast-ssd")
    testbase.assert_equal(info.phase, "Bound")
    testbase.assert_equal(info.capacity, "50Gi")
    return


def test_ingress_info_reads_load_balancer_addresses():
    """
        Ingress addresses are read from ``status.loadBalancer.ingress``.
    """
    payload = {
        "metadata": {"name": "edge", "namespace": "default"},
        "spec": {"rules": [{"host": "app.example.com"}]},
        "status": {
            "loadBalancer": {
                "ingress": [{"ip": "203.0.113.7"}, {"hostname": "lb.example.com"}],
            },
        },
    }
    info = _ingress_info_from_sdk(wrap_api_value(payload))
    testbase.assert_equal(info.hosts, ["app.example.com"])
    testbase.assert_equal(
        info.load_balancer_addresses, ["203.0.113.7", "lb.example.com"],
    )
    return


def test_wait_for_available_returns_for_available_deployment():
    """
        wait_for_available returns for a Deployment the API server reports
        as fully available, instead of polling until the timeout.
    """
    client, session = _build_rest_backed_client()
    available = {
        "metadata": {"name": "web", "namespace": "default"},
        "spec": {"replicas": 3},
        "status": {"availableReplicas": 3, "readyReplicas": 3, "updatedReplicas": 3},
    }
    session.script(
        method="GET", path=DEPLOYMENT_PATH + "/web", status_code=200,
        payload=available,
    )

    info = client.deployments.wait_for_available(name="web", aspects=_fast_aspects())

    testbase.assert_equal(info.available_replicas, 3)
    testbase.assert_equal(len(session.requests), 1)
    return


# ----------------------------------------------------------------------
# Job phase comes from the Job's conditions (MYT-369)
# ----------------------------------------------------------------------


def test_job_phase_running_while_retrying_under_backoff_limit():
    """
        A Job with a failed pod that the controller is still retrying is
        Running, not Failed.
    """
    status = {"failed": 1, "active": 1}
    info = _job_info_from_sdk(_job_payload(status=status, backoff_limit=4))
    testbase.assert_equal(info.phase, "Running")
    testbase.assert_equal(info.failed, 1)
    return


def test_job_phase_running_until_all_completions():
    """
        A Job with one of five completions done is Running, not Succeeded.
    """
    status = {"succeeded": 1, "active": 2}
    info = _job_info_from_sdk(_job_payload(status=status, completions=5))
    testbase.assert_equal(info.phase, "Running")
    return


def test_job_phase_follows_terminal_conditions():
    """
        ``Complete`` / ``Failed`` conditions with status "True" decide the
        phase, whatever the pod counters say.
    """
    complete = {
        "succeeded": 5,
        "failed": 2,
        "conditions": [
            {"type": "SuccessCriteriaMet", "status": "True"},
            {"type": "Complete", "status": "True"},
        ],
    }
    info = _job_info_from_sdk(_job_payload(status=complete, completions=5))
    testbase.assert_equal(info.phase, "Succeeded")

    failed = {
        "succeeded": 1,
        "failed": 5,
        "conditions": [
            {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded"},
        ],
    }
    info = _job_info_from_sdk(_job_payload(status=failed, completions=3))
    testbase.assert_equal(info.phase, "Failed")
    return


def test_job_phase_running_when_no_terminal_condition_is_true():
    """
        Conditions that are not terminal, or not "True", leave the Job
        Running.
    """
    status = {
        "active": 1,
        "failed": 1,
        "conditions": [
            {"type": "Suspended", "status": "False"},
            {"type": "Failed", "status": "False"},
        ],
    }
    info = _job_info_from_sdk(_job_payload(status=status, backoff_limit=4))
    testbase.assert_equal(info.phase, "Running")
    return


def test_job_phase_without_conditions_compares_completions():
    """
        Without any condition the succeeded count is compared with
        ``spec.completions``.
    """
    done = _job_info_from_sdk(
        _job_payload(status={"succeeded": 2}, completions=2)
    )
    testbase.assert_equal(done.phase, "Succeeded")

    partial = _job_info_from_sdk(
        _job_payload(status={"succeeded": 1}, completions=2)
    )
    testbase.assert_equal(partial.phase, "Running")
    return


def test_wait_for_completion_survives_a_retried_pod_failure():
    """
        wait_for_completion keeps waiting while the Job retries a failed
        pod and returns once the Job reports Complete.
    """
    client, session = _build_rest_backed_client()
    retrying = _job_payload(status={"failed": 1, "active": 1}, backoff_limit=4)
    finished = _job_payload(
        status={
            "failed": 1,
            "succeeded": 1,
            "conditions": [{"type": "Complete", "status": "True"}],
        },
        backoff_limit=4,
    )
    session.script(
        method="GET", path=JOB_PATH + "/train", status_code=200, payload=retrying,
    )
    session.script(
        method="GET", path=JOB_PATH + "/train", status_code=200, payload=finished,
    )

    info = client.jobs.wait_for_completion(name="train", aspects=_fast_aspects())

    testbase.assert_equal(info.phase, "Succeeded")
    testbase.assert_equal(len(session.requests), 2)
    return


# ----------------------------------------------------------------------
# Job delete removes the Job's pods (MYT-563)
# ----------------------------------------------------------------------


def test_job_delete_sends_background_propagation_policy():
    """
        delete sends DeleteOptions with propagationPolicy Background, so
        the API server removes the Job's pods with the Job.
    """
    client, session = _build_rest_backed_client()
    session.script(
        method="DELETE", path=JOB_PATH + "/train", status_code=200,
        payload={"kind": "Status", "status": "Success"},
    )

    client.jobs.delete(name="train")

    testbase.assert_equal(len(session.requests), 1)
    sent = json.loads(session.requests[0]["data"])
    testbase.assert_equal(sent["kind"], "DeleteOptions")
    testbase.assert_equal(sent["propagationPolicy"], "Background")
    return


def test_job_delete_propagation_policy_can_be_chosen_or_left_out():
    """
        The caller can choose another policy, or pass ``None`` to send no
        delete options at all.
    """
    client, facades = build_fake_client()

    client.jobs.delete(name="a", propagation_policy="Orphan")
    orphan_call = client.batch_v1_api.delete_namespaced_job.call_args
    testbase.assert_equal(
        orphan_call.kwargs["body"]["propagationPolicy"], "Orphan",
    )

    client.jobs.delete(name="b", propagation_policy=None)
    bare_call = client.batch_v1_api.delete_namespaced_job.call_args
    testbase.assert_true(bare_call.kwargs["body"] is None)
    return


# ----------------------------------------------------------------------
# Workload selectors hold only the stable labels (MYT-862)
# ----------------------------------------------------------------------


def test_deployment_selector_excludes_caller_labels():
    """
        The Deployment selector holds only the managed labels; the
        caller's labels stay on the resource and on the pod template.
    """
    client, facades = build_fake_client()
    spec = DeploymentSpec(name="web", image="nginx", labels={"tier": "a"})

    client.deployments.apply(spec=spec)

    stored = facades["deployment"].api.store.items[("default", "web")]
    expected_selector = {
        MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
        SPEC_NAME_LABEL_KEY: "web",
    }
    testbase.assert_equal(stored["spec"]["selector"]["matchLabels"], expected_selector)
    testbase.assert_equal(stored["metadata"]["labels"]["tier"], "a")

    template_labels = stored["spec"]["template"]["metadata"]["labels"]
    testbase.assert_equal(template_labels["tier"], "a")
    for label_key, label_value in expected_selector.items():
        testbase.assert_equal(template_labels[label_key], label_value)
    return


def test_deployment_reapply_with_changed_labels_keeps_selector():
    """
        Re-applying with a changed caller label sends the same selector, so
        the patch does not try to change an immutable field.
    """
    client, facades = build_fake_client()

    client.deployments.apply(
        spec=DeploymentSpec(name="web", image="nginx", labels={"tier": "a"}),
    )
    store = facades["deployment"].api.store
    first_selector = dict(store.items[("default", "web")]["spec"]["selector"]["matchLabels"])

    client.deployments.apply(
        spec=DeploymentSpec(name="web", image="nginx", labels={"tier": "b"}),
    )
    patched = store.items[("default", "web")]

    testbase.assert_equal(len(store.patch_calls), 1)
    testbase.assert_equal(patched["spec"]["selector"]["matchLabels"], first_selector)
    testbase.assert_equal(patched["spec"]["template"]["metadata"]["labels"]["tier"], "b")
    return


def test_statefulset_selector_excludes_caller_labels():
    """
        The StatefulSet selector holds only the managed labels.
    """
    client, facades = build_fake_client()
    spec = StatefulSetSpec(
        name="db", image="postgres", service_name="db-svc", labels={"tier": "data"},
    )

    client.statefulsets.apply(spec=spec)

    stored = facades["statefulset"].api.store.items[("default", "db")]
    expected_selector = {
        MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
        SPEC_NAME_LABEL_KEY: "db",
    }
    testbase.assert_equal(stored["spec"]["selector"]["matchLabels"], expected_selector)
    testbase.assert_equal(stored["spec"]["template"]["metadata"]["labels"]["tier"], "data")
    return
