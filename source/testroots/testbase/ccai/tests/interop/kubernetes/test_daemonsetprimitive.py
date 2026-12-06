"""
    .. module:: test_daemonsetprimitive
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: CRUD, idempotency, adoption-prevention, waiter and wire
        tests for the DaemonSet primitive (``KubernetesClient.daemonsets``).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json

from unittest.mock import MagicMock

from ccai import testbase

from ccai.errors.exceptions import SemanticError
from ccai.restclient.kubernetes.apiobject import wrap_api_value

from ccai.interop.kubernetes.aspectskubernetes import AspectsKubernetes
from ccai.interop.kubernetes.exceptions.kuberneteserrors import (
    KubernetesConflictError,
    KubernetesForbiddenError,
    KubernetesResourceNotFoundError,
    KubernetesWaitTimeoutError,
)
from ccai.interop.kubernetes.model.workloadinfo import DaemonSetInfo
from ccai.interop.kubernetes.specs.workloadspecs import DaemonSetSpec
from ccai.interop.kubernetes.workload import (
    MANAGED_LABEL_KEY,
    MANAGED_LABEL_VALUE,
    SPEC_NAME_LABEL_KEY,
)
from ccai.interop.kubernetes.workload.daemonsetprimitive import (
    DaemonSetPrimitive,
    _daemonset_info_from_sdk,
)

from .fakeclient import build_fake_client
from .test_restclientcontract import _build_rest_backed_client


DAEMONSET_PATH = "/apis/apps/v1/namespaces/default/daemonsets"
SUNK_PATH = "/apis/apps/v1/namespaces/sunk/daemonsets"


def _fast_aspects(*, completion_timeout=5.0):
    """
        Build aspects with a near-zero poll interval for fast tests.

        :param completion_timeout: The overall completion timeout.

        :returns: An :class:`AspectsKubernetes` tuned for tests.
    """
    aspects = AspectsKubernetes(
        completion_timeout=completion_timeout,
        poll_interval=0.0,
    )
    return aspects


def _daemonset_store(facades):
    """
        Return the fake store backing the DaemonSet generic verbs.

        :param facades: The facades returned by ``build_fake_client``.

        :returns: The :class:`FakeResourceStore` for ``daemonsets``.
    """
    store = facades["daemonset"].api_for("daemonsets").store
    return store


def _info(*, desired, ready, updated, generation=2, observed_generation=2):
    """
        Build a :class:`DaemonSetInfo` with the given rollout counters.

        :param desired: ``desiredNumberScheduled``.
        :param ready: ``numberReady``.
        :param updated: ``updatedNumberScheduled``.
        :param generation: ``metadata.generation``.
        :param observed_generation: ``status.observedGeneration``.

        :returns: The :class:`DaemonSetInfo`.
    """
    info = DaemonSetInfo(
        name="slurmd",
        namespace="default",
        desired_number_scheduled=desired,
        current_number_scheduled=desired,
        number_ready=ready,
        updated_number_scheduled=updated,
        number_available=ready,
        generation=generation,
        observed_generation=observed_generation,
    )
    return info


# ----------------------------------------------------------------------
# The client exposes the primitive (MYT-077 consumer probe)
# ----------------------------------------------------------------------


def test_client_exposes_daemonsets_primitive():
    """
        ``getattr(kube, "daemonsets", None)`` finds a DaemonSetPrimitive,
        which is how the CoreWeave venue looks the group up.
    """
    client, facades = build_fake_client()
    primitive = getattr(client, "daemonsets", None)
    testbase.assert_true(isinstance(primitive, DaemonSetPrimitive))
    testbase.assert_equal(primitive.kind, "DaemonSet")
    return


# ----------------------------------------------------------------------
# DaemonSetPrimitiveTests (fake transport)
# ----------------------------------------------------------------------


def test_daemonset_apply_creates_with_managed_labels():
    """
        apply creates an absent DaemonSet with the managed labels and no
        replica count.
    """
    client, facades = build_fake_client()
    spec = DaemonSetSpec(
        name="slurmd",
        image="slurmd:stable",
        container_port=6818,
        env={"B": "2", "A": "1"},
        node_selector={"gpu.nvidia.com/class": "H100"},
    )

    info = client.daemonsets.apply(spec=spec)

    testbase.assert_equal(info.name, "slurmd")
    store = _daemonset_store(facades)
    testbase.assert_equal(store.create_calls, [("default", "slurmd")])

    stored = store.items[("default", "slurmd")]
    testbase.assert_equal(stored["apiVersion"], "apps/v1")
    testbase.assert_equal(stored["kind"], "DaemonSet")
    testbase.assert_true("replicas" not in stored["spec"])
    testbase.assert_equal(stored["metadata"]["labels"][MANAGED_LABEL_KEY], MANAGED_LABEL_VALUE)
    testbase.assert_equal(stored["metadata"]["labels"][SPEC_NAME_LABEL_KEY], "slurmd")

    pod_spec = stored["spec"]["template"]["spec"]
    testbase.assert_equal(pod_spec["nodeSelector"], {"gpu.nvidia.com/class": "H100"})
    container = pod_spec["containers"][0]
    testbase.assert_equal(container["image"], "slurmd:stable")
    testbase.assert_equal(container["ports"], [{"containerPort": 6818}])
    testbase.assert_equal(
        container["env"], [{"name": "A", "value": "1"}, {"name": "B", "value": "2"}],
    )
    return


def test_daemonset_selector_excludes_caller_labels():
    """
        The selector holds only the managed labels; the caller's labels
        go on the resource and the pod template.
    """
    client, facades = build_fake_client()
    spec = DaemonSetSpec(name="slurmd", image="slurmd", labels={"codecraftai-run-id": "r1"})

    client.daemonsets.apply(spec=spec)

    stored = _daemonset_store(facades).items[("default", "slurmd")]
    expected_selector = {
        MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
        SPEC_NAME_LABEL_KEY: "slurmd",
    }
    testbase.assert_equal(stored["spec"]["selector"]["matchLabels"], expected_selector)
    testbase.assert_equal(stored["metadata"]["labels"]["codecraftai-run-id"], "r1")
    template_labels = stored["spec"]["template"]["metadata"]["labels"]
    testbase.assert_equal(template_labels["codecraftai-run-id"], "r1")
    return


def test_daemonset_apply_twice_is_idempotent():
    """
        A second apply patches rather than re-creating.
    """
    client, facades = build_fake_client()
    spec = DaemonSetSpec(name="slurmd", image="slurmd")

    client.daemonsets.apply(spec=spec)
    client.daemonsets.apply(spec=spec)

    store = _daemonset_store(facades)
    testbase.assert_equal(len(store.create_calls), 1)
    testbase.assert_equal(len(store.patch_calls), 1)
    return


def test_daemonset_apply_against_unmanaged_raises():
    """
        apply against a foreign DaemonSet raises KubernetesConflictError
        and does not patch it.
    """
    client, facades = build_fake_client()
    store = _daemonset_store(facades)
    store.items[("default", "slurmd")] = {
        "metadata": {"name": "slurmd", "labels": {"owner": "someone-else"}}
    }

    with testbase.raises(KubernetesConflictError):
        client.daemonsets.apply(spec=DaemonSetSpec(name="slurmd", image="slurmd"))

    testbase.assert_equal(store.patch_calls, [])
    return


def test_daemonset_apply_uses_the_given_namespace():
    """
        apply(spec=..., namespace=...) targets the given namespace, the
        call shape the CoreWeave venue uses.
    """
    client, facades = build_fake_client()

    info = client.daemonsets.apply(
        spec=DaemonSetSpec(name="slurmd", image="slurmd"), namespace="sunk",
    )

    testbase.assert_equal(info.name, "slurmd")
    testbase.assert_equal(_daemonset_store(facades).create_calls, [("sunk", "slurmd")])
    create_call = client.apps_v1_api.create_namespaced.call_args
    testbase.assert_equal(create_call.kwargs["plural"], "daemonsets")
    testbase.assert_equal(create_call.kwargs["namespace"], "sunk")
    return


def test_daemonset_spec_missing_image_raises():
    """
        A DaemonSetSpec missing its image raises SemanticError on apply
        and nothing is sent.
    """
    client, facades = build_fake_client()
    spec = DaemonSetSpec(name="slurmd", image="slurmd")
    spec.image = None

    with testbase.raises(SemanticError):
        client.daemonsets.apply(spec=spec)

    testbase.assert_equal(client.apps_v1_api.read_namespaced.call_count, 0)
    return


def test_daemonset_get_missing_raises_not_found():
    """
        get(name=..., namespace=...) of an absent DaemonSet raises
        KubernetesResourceNotFoundError.
    """
    client, facades = build_fake_client()
    with testbase.raises(KubernetesResourceNotFoundError):
        client.daemonsets.get(name="absent", namespace="sunk")
    return


def test_daemonset_get_returns_labels():
    """
        get returns the labels the venue's ownership check reads.
    """
    client, facades = build_fake_client()
    client.daemonsets.apply(
        spec=DaemonSetSpec(name="slurmd", image="slurmd", labels={"codecraftai-run-id": "r1"}),
        namespace="sunk",
    )

    info = client.daemonsets.get(name="slurmd", namespace="sunk")

    testbase.assert_equal(info.labels["codecraftai-run-id"], "r1")
    return


def test_daemonset_delete_is_idempotent():
    """
        delete(name=..., namespace=...) of an absent DaemonSet returns
        without raising.
    """
    client, facades = build_fake_client()
    client.daemonsets.delete(name="absent", namespace="sunk")
    return


def test_daemonset_delete_removes_it():
    """
        delete removes a stored DaemonSet.
    """
    client, facades = build_fake_client()
    client.daemonsets.apply(spec=DaemonSetSpec(name="slurmd", image="slurmd"))

    client.daemonsets.delete(name="slurmd")

    store = _daemonset_store(facades)
    testbase.assert_equal(len(store.items), 0)
    testbase.assert_equal(store.delete_calls, [("default", "slurmd")])
    return


def test_daemonset_list_returns_typed_dtos_and_forwards_selector():
    """
        list(namespace=..., label_selector=...) returns DaemonSetInfo DTOs
        and forwards the selector.
    """
    client, facades = build_fake_client()
    client.daemonsets.apply(spec=DaemonSetSpec(name="a", image="busybox"), namespace="sunk")
    client.daemonsets.apply(spec=DaemonSetSpec(name="b", image="busybox"), namespace="sunk")

    listing = client.daemonsets.list(namespace="sunk", label_selector="codecraftai-run-id=r1")

    names = sorted([item.name for item in listing])
    testbase.assert_equal(names, ["a", "b"])
    for item in listing:
        testbase.assert_true(isinstance(item, DaemonSetInfo))
    list_call = client.apps_v1_api.list_namespaced.call_args
    testbase.assert_equal(list_call.kwargs["plural"], "daemonsets")
    testbase.assert_equal(list_call.kwargs["label_selector"], "codecraftai-run-id=r1")
    return


# ----------------------------------------------------------------------
# DTO built from the API's wire names
# ----------------------------------------------------------------------


def test_daemonset_info_reads_wire_names():
    """
        The rollout counters and generations are read from the camelCase
        fields the API server sends, from an ApiObject and a dict alike.
    """
    payload = {
        "metadata": {
            "name": "slurmd", "namespace": "default", "generation": 4,
            "labels": {"a": "b"},
        },
        "status": {
            "desiredNumberScheduled": 5,
            "currentNumberScheduled": 5,
            "numberReady": 4,
            "updatedNumberScheduled": 3,
            "numberAvailable": 2,
            "observedGeneration": 3,
        },
    }

    for daemonset_object in (wrap_api_value(payload), payload):
        info = _daemonset_info_from_sdk(daemonset_object)
        testbase.assert_equal(info.desired_number_scheduled, 5)
        testbase.assert_equal(info.current_number_scheduled, 5)
        testbase.assert_equal(info.number_ready, 4)
        testbase.assert_equal(info.updated_number_scheduled, 3)
        testbase.assert_equal(info.number_available, 2)
        testbase.assert_equal(info.generation, 4)
        testbase.assert_equal(info.observed_generation, 3)
        testbase.assert_equal(info.labels, {"a": "b"})
    return


def test_daemonset_info_without_status_is_zeroed():
    """
        A freshly created DaemonSet with no status reports zero counters.
    """
    payload = {"metadata": {"name": "slurmd", "namespace": "default", "generation": 1}}
    info = _daemonset_info_from_sdk(payload)
    testbase.assert_equal(info.desired_number_scheduled, 0)
    testbase.assert_equal(info.observed_generation, 0)
    testbase.assert_equal(info.generation, 1)
    return


# ----------------------------------------------------------------------
# DaemonSetWaiterTests
# ----------------------------------------------------------------------


def test_daemonset_wait_converges_on_rollout_complete():
    """
        wait_for_ready returns once every desired node runs a ready,
        updated pod.
    """
    client, facades = build_fake_client()
    sequence = [
        _info(desired=3, ready=1, updated=1),
        _info(desired=3, ready=3, updated=2),
        _info(desired=3, ready=3, updated=3),
    ]
    client.daemonsets.get = MagicMock(side_effect=sequence)

    result = client.daemonsets.wait_for_ready(name="slurmd", aspects=_fast_aspects())

    testbase.assert_equal(result.number_ready, 3)
    testbase.assert_equal(client.daemonsets.get.call_count, 3)
    return


def test_daemonset_wait_requires_observed_generation():
    """
        Counters from an older generation do not count as ready until the
        controller has observed the current generation.
    """
    client, facades = build_fake_client()
    sequence = [
        _info(desired=3, ready=3, updated=3, generation=3, observed_generation=2),
        _info(desired=3, ready=3, updated=3, generation=3, observed_generation=3),
    ]
    client.daemonsets.get = MagicMock(side_effect=sequence)

    result = client.daemonsets.wait_for_ready(name="slurmd", aspects=_fast_aspects())

    testbase.assert_equal(result.observed_generation, 3)
    testbase.assert_equal(client.daemonsets.get.call_count, 2)
    return


def test_daemonset_wait_requires_updated_pods():
    """
        Ready pods of the old template are not a finished rollout.
    """
    client, facades = build_fake_client()
    stale = _info(desired=3, ready=3, updated=1)
    client.daemonsets.get = MagicMock(return_value=stale)

    with testbase.raises(KubernetesWaitTimeoutError):
        client.daemonsets.wait_for_ready(
            name="slurmd", aspects=_fast_aspects(completion_timeout=0.05),
        )
    return


def test_daemonset_wait_with_no_matching_nodes_is_ready():
    """
        A DaemonSet whose node selector matches no node is ready once the
        controller has observed it.
    """
    client, facades = build_fake_client()
    client.daemonsets.get = MagicMock(return_value=_info(desired=0, ready=0, updated=0))

    result = client.daemonsets.wait_for_ready(name="slurmd", aspects=_fast_aspects())

    testbase.assert_equal(result.desired_number_scheduled, 0)
    return


def test_daemonset_wait_times_out_when_not_ready():
    """
        wait_for_ready raises KubernetesWaitTimeoutError carrying the last
        observed DaemonSetInfo.
    """
    client, facades = build_fake_client()
    client.daemonsets.get = MagicMock(return_value=_info(desired=3, ready=2, updated=3))

    with testbase.raises(KubernetesWaitTimeoutError) as captured:
        client.daemonsets.wait_for_ready(
            name="slurmd", aspects=_fast_aspects(completion_timeout=0.05),
        )

    testbase.assert_equal(captured.exception.observed.number_ready, 2)
    return


# ----------------------------------------------------------------------
# Through the real KubernetesRestClient (scripted session on the wire)
# ----------------------------------------------------------------------


def test_daemonset_apply_through_rest_client_sends_create():
    """
        apply of an absent DaemonSet reads 404, then POSTs the manifest to
        the apps/v1 daemonsets collection.
    """
    client, session = _build_rest_backed_client()
    created = {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {"name": "slurmd", "namespace": "sunk", "generation": 1},
        "status": {},
    }
    session.script(method="POST", path=SUNK_PATH, status_code=201, payload=created)

    info = client.daemonsets.apply(
        spec=DaemonSetSpec(name="slurmd", image="slurmd:stable"), namespace="sunk",
    )

    testbase.assert_equal(info.name, "slurmd")
    testbase.assert_equal(info.namespace, "sunk")
    methods = [request["method"] for request in session.requests]
    testbase.assert_equal(methods, ["GET", "POST"])
    testbase.assert_equal(session.requests[0]["path"], SUNK_PATH + "/slurmd")
    testbase.assert_equal(session.requests[1]["path"], SUNK_PATH)

    sent = json.loads(session.requests[1]["data"])
    testbase.assert_equal(sent["kind"], "DaemonSet")
    testbase.assert_equal(sent["metadata"]["name"], "slurmd")
    testbase.assert_equal(sent["spec"]["template"]["spec"]["containers"][0]["image"], "slurmd:stable")
    return


def test_daemonset_reapply_through_rest_client_sends_patch():
    """
        apply of an existing managed DaemonSet PATCHes it in place.
    """
    client, session = _build_rest_backed_client()
    existing = {
        "apiVersion": "apps/v1",
        "kind": "DaemonSet",
        "metadata": {
            "name": "slurmd", "namespace": "default",
            "labels": {MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE},
        },
    }
    session.script(method="GET", path=DAEMONSET_PATH + "/slurmd", status_code=200, payload=existing)
    session.script(method="PATCH", path=DAEMONSET_PATH + "/slurmd", status_code=200, payload=existing)

    client.daemonsets.apply(spec=DaemonSetSpec(name="slurmd", image="slurmd"))

    methods = [request["method"] for request in session.requests]
    testbase.assert_equal(methods, ["GET", "PATCH"])
    return


def test_daemonset_get_absent_through_rest_client_raises_not_found():
    """
        get of a DaemonSet that is not there raises the typed not-found
        error with status 404.
    """
    client, session = _build_rest_backed_client()

    with testbase.raises(KubernetesResourceNotFoundError) as captured:
        client.daemonsets.get(name="absent")

    testbase.assert_equal(captured.exception.status_code, 404)
    testbase.assert_equal(session.requests[0]["path"], DAEMONSET_PATH + "/absent")
    return


def test_daemonset_get_forbidden_through_rest_client_is_not_absent():
    """
        A 403 on get surfaces as KubernetesForbiddenError, not as the
        not-found error a caller would treat as "absent".
    """
    client, session = _build_rest_backed_client()
    forbidden = {"kind": "Status", "reason": "Forbidden", "code": 403}
    session.script(method="GET", path=DAEMONSET_PATH + "/secret", status_code=403, payload=forbidden)

    with testbase.raises(KubernetesForbiddenError):
        client.daemonsets.get(name="secret")
    return


def test_daemonset_delete_absent_through_rest_client_is_success():
    """
        delete of a DaemonSet that is not there sends one DELETE and
        returns without raising.
    """
    client, session = _build_rest_backed_client()

    client.daemonsets.delete(name="absent")

    testbase.assert_equal(len(session.requests), 1)
    testbase.assert_equal(session.requests[0]["method"], "DELETE")
    testbase.assert_equal(session.requests[0]["path"], DAEMONSET_PATH + "/absent")
    return


def test_daemonset_wait_for_ready_through_rest_client():
    """
        wait_for_ready polls the DaemonSet until its rollout is complete.
    """
    client, session = _build_rest_backed_client()
    rolling = {
        "metadata": {"name": "slurmd", "namespace": "default", "generation": 2},
        "status": {
            "observedGeneration": 2, "desiredNumberScheduled": 2,
            "numberReady": 1, "updatedNumberScheduled": 2,
        },
    }
    done = {
        "metadata": {"name": "slurmd", "namespace": "default", "generation": 2},
        "status": {
            "observedGeneration": 2, "desiredNumberScheduled": 2,
            "numberReady": 2, "updatedNumberScheduled": 2,
        },
    }
    session.script(method="GET", path=DAEMONSET_PATH + "/slurmd", status_code=200, payload=rolling)
    session.script(method="GET", path=DAEMONSET_PATH + "/slurmd", status_code=200, payload=done)

    info = client.daemonsets.wait_for_ready(name="slurmd", aspects=_fast_aspects())

    testbase.assert_equal(info.number_ready, 2)
    testbase.assert_equal(len(session.requests), 2)
    return
