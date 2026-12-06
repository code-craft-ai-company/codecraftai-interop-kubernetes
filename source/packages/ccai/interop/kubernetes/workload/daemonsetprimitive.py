"""
    .. module:: daemonsetprimitive
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Provides :class:`DaemonSetPrimitive`, the typed helper for
        Kubernetes DaemonSets (``/apis/apps/v1`` ``daemonsets``).

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


from typing import Dict, List, Optional

from ccai.interop.kubernetes.aspectskubernetes import (
    AspectsKubernetes,
    DEFAULT_KUBERNETES_ASPECTS,
)
from ccai.interop.kubernetes.model.workloadinfo import DaemonSetInfo
from ccai.interop.kubernetes.specs.workloadspecs import DaemonSetSpec
from ccai.interop.kubernetes.workload.jobprimitive import _attr
from ccai.interop.kubernetes.workload.workloadprimitive import WorkloadPrimitive


# The plural resource name of a DaemonSet in the ``apps/v1`` api group. The
# REST client's ``apps_v1`` group has no DaemonSet-named verbs, so the
# primitive uses its generic namespaced verbs (``create_namespaced``,
# ``read_namespaced``, ...) with this plural; they exist in every 1.x
# release of codecraftai-restclient-kubernetes.
DAEMONSET_PLURAL = "daemonsets"


def _daemonset_info_from_sdk(daemonset_object: object) -> DaemonSetInfo:
    """
        Build a :class:`DaemonSetInfo` from an API DaemonSet object.

        :param daemonset_object: The REST client's ``ApiObject`` for the
            DaemonSet, an equivalent dict, or an SDK-style object.

        :returns: A populated :class:`DaemonSetInfo`.
    """
    metadata = _attr(daemonset_object, "metadata")
    name = _attr(metadata, "name") or ""
    namespace = _attr(metadata, "namespace") or ""
    labels = _attr(metadata, "labels") or {}
    generation = _attr(metadata, "generation") or 0

    status = _attr(daemonset_object, "status")
    desired = _attr(status, "desired_number_scheduled") or 0
    current = _attr(status, "current_number_scheduled") or 0
    ready = _attr(status, "number_ready") or 0
    updated = _attr(status, "updated_number_scheduled") or 0
    available = _attr(status, "number_available") or 0
    observed_generation = _attr(status, "observed_generation") or 0

    daemonset_info = DaemonSetInfo(
        name=name,
        namespace=namespace,
        desired_number_scheduled=desired,
        current_number_scheduled=current,
        number_ready=ready,
        updated_number_scheduled=updated,
        number_available=available,
        generation=generation,
        observed_generation=observed_generation,
        labels=dict(labels),
    )
    return daemonset_info


def _daemonset_rollout_complete(info: DaemonSetInfo) -> bool:
    """
        Report whether a DaemonSet's rollout is complete.

        The controller must have observed the current generation
        (``observedGeneration >= generation``), and every node that should
        run the daemon pod must run the updated pod and have it ready
        (``updatedNumberScheduled == desiredNumberScheduled`` and
        ``numberReady == desiredNumberScheduled``). A DaemonSet whose node
        selector matches no node is complete once observed.

        :param info: The observed :class:`DaemonSetInfo`.

        :returns: ``True`` when the rollout is complete.
    """
    observed = info.observed_generation >= info.generation
    updated = info.updated_number_scheduled == info.desired_number_scheduled
    ready = info.number_ready == info.desired_number_scheduled

    rtnval = observed and updated and ready
    return rtnval


class DaemonSetPrimitive(WorkloadPrimitive):
    """
        Typed helper for Kubernetes DaemonSets.

        Exposes ``apply`` / ``delete`` / ``get`` / ``list`` and the
        :meth:`wait_for_ready` waiter.
    """

    KIND = "DaemonSet"

    def apply(self, *, spec: DaemonSetSpec, namespace: Optional[str] = None, aspects: AspectsKubernetes = DEFAULT_KUBERNETES_ASPECTS) -> DaemonSetInfo:
        """
            Create or patch the DaemonSet (read-before-create idempotent
            apply) with the codecraftai-managed labels attached.

            The pod selector holds only the codecraftai-managed labels
            (see :meth:`selector_labels`); the labels of ``spec.labels`` go
            on the resource and on the pod template, so a later apply may
            change them.

            :param spec: The :class:`DaemonSetSpec` request payload.
            :param namespace: The target namespace.
            :param aspects: Behaviour parameters for the call.

            :returns: A :class:`DaemonSetInfo`.
            :raises: SemanticError, KubernetesConflictError, KubernetesApiError
        """
        spec.validate()

        resolved_namespace = self.client.resolve_namespace(namespace)
        logger = self._logger(aspects)

        labels = self.managed_labels(spec_name=spec.name, extra=spec.labels)
        selector_labels = self.selector_labels(spec_name=spec.name)

        env_list = []
        for env_key in sorted(spec.env.keys()):
            env_list.append({"name": env_key, "value": spec.env[env_key]})

        container: Dict[str, object] = {"name": spec.name, "image": spec.image}

        if spec.container_port is not None:
            container["ports"] = [{"containerPort": spec.container_port}]

        if len(env_list) > 0:
            container["env"] = env_list

        if len(spec.resources) > 0:
            container["resources"] = spec.resources

        pod_spec: Dict[str, object] = {"containers": [container]}
        if len(spec.node_selector) > 0:
            pod_spec["nodeSelector"] = spec.node_selector

        body: Dict[str, object] = {
            "apiVersion": "apps/v1",
            "kind": "DaemonSet",
            "metadata": {"name": spec.name, "labels": labels},
            "spec": {
                "selector": {"matchLabels": selector_labels},
                "template": {
                    "metadata": {"labels": labels},
                    "spec": pod_spec,
                },
            },
        }

        existing = self.get_existing_or_none(
            getter=lambda: self.client.apps_v1_api.read_namespaced(
                plural=DAEMONSET_PLURAL,
                namespace=resolved_namespace,
                name=spec.name,
                timeout_seconds=aspects.timeout_seconds,
            ),
        )

        if existing is None:
            logger.log(aspects.logging_level, "Creating DaemonSet '%s'.", spec.name)
            created = self.call_sdk(
                lambda: self.client.apps_v1_api.create_namespaced(
                    plural=DAEMONSET_PLURAL,
                    namespace=resolved_namespace,
                    body=body,
                    timeout_seconds=aspects.timeout_seconds,
                ),
                description="create DaemonSet",
            )
            result = _daemonset_info_from_sdk(created)
            return result

        existing_labels = _attr(_attr(existing, "metadata"), "labels")
        self.assert_adoptable(name=spec.name, existing_labels=existing_labels)

        logger.log(aspects.logging_level, "Patching DaemonSet '%s'.", spec.name)
        patched = self.call_sdk(
            lambda: self.client.apps_v1_api.patch_namespaced(
                plural=DAEMONSET_PLURAL,
                namespace=resolved_namespace,
                name=spec.name,
                body=body,
                timeout_seconds=aspects.timeout_seconds,
            ),
            description="patch DaemonSet",
        )
        result = _daemonset_info_from_sdk(patched)
        return result

    def delete(self, *, name: str, namespace: Optional[str] = None, aspects: AspectsKubernetes = DEFAULT_KUBERNETES_ASPECTS) -> None:
        """
            Delete the DaemonSet. An absent DaemonSet is success.

            :param name: The DaemonSet name.
            :param namespace: The target namespace.
            :param aspects: Behaviour parameters for the call.

            :returns: ``None``
            :raises: KubernetesApiError
        """
        resolved_namespace = self.client.resolve_namespace(namespace)
        logger = self._logger(aspects)
        logger.log(aspects.logging_level, "Deleting DaemonSet '%s'.", name)

        self.get_existing_or_none(
            getter=lambda: self.client.apps_v1_api.delete_namespaced(
                plural=DAEMONSET_PLURAL,
                namespace=resolved_namespace,
                name=name,
                timeout_seconds=aspects.timeout_seconds,
            ),
        )
        return

    def get(self, *, name: str, namespace: Optional[str] = None, aspects: AspectsKubernetes = DEFAULT_KUBERNETES_ASPECTS) -> DaemonSetInfo:
        """
            Read the DaemonSet and return its typed DTO.

            :param name: The DaemonSet name.
            :param namespace: The target namespace.
            :param aspects: Behaviour parameters for the call.

            :returns: A :class:`DaemonSetInfo`.
            :raises: KubernetesResourceNotFoundError, KubernetesApiError
        """
        resolved_namespace = self.client.resolve_namespace(namespace)

        daemonset_object = self.call_sdk(
            lambda: self.client.apps_v1_api.read_namespaced(
                plural=DAEMONSET_PLURAL,
                namespace=resolved_namespace,
                name=name,
                timeout_seconds=aspects.timeout_seconds,
            ),
            description="read DaemonSet",
        )
        result = _daemonset_info_from_sdk(daemonset_object)
        return result

    def list(self, *, namespace: Optional[str] = None, label_selector: Optional[str] = None, aspects: AspectsKubernetes = DEFAULT_KUBERNETES_ASPECTS) -> List[DaemonSetInfo]:
        """
            List the DaemonSets in a namespace.

            :param namespace: The target namespace.
            :param label_selector: An optional label selector.
            :param aspects: Behaviour parameters for the call.

            :returns: A list of :class:`DaemonSetInfo`.
            :raises: KubernetesApiError
        """
        resolved_namespace = self.client.resolve_namespace(namespace)

        effective_selector = label_selector
        if effective_selector is None:
            effective_selector = ""

        daemonset_list = self.call_sdk(
            lambda: self.client.apps_v1_api.list_namespaced(
                plural=DAEMONSET_PLURAL,
                namespace=resolved_namespace,
                label_selector=effective_selector,
                timeout_seconds=aspects.timeout_seconds,
            ),
            description="list DaemonSets",
        )

        results: List[DaemonSetInfo] = []
        items = _attr(daemonset_list, "items")
        if items is not None:
            for daemonset_object in items:
                results.append(_daemonset_info_from_sdk(daemonset_object))

        return results

    def wait_for_ready(self, *, name: str, namespace: Optional[str] = None, aspects: AspectsKubernetes = DEFAULT_KUBERNETES_ASPECTS) -> DaemonSetInfo:
        """
            Block until the DaemonSet's rollout is complete:
            ``status.observedGeneration >= metadata.generation``,
            ``status.updatedNumberScheduled == status.desiredNumberScheduled``
            and ``status.numberReady == status.desiredNumberScheduled``.

            :param name: The DaemonSet name.
            :param namespace: The target namespace.
            :param aspects: Behaviour parameters for the call.

            :returns: The :class:`DaemonSetInfo` observed when ready.
            :raises: KubernetesWaitTimeoutError
        """
        resolved_namespace = self.client.resolve_namespace(namespace)

        def probe():
            info = self.get(
                name=name,
                namespace=resolved_namespace,
                aspects=aspects,
            )
            if _daemonset_rollout_complete(info) is True:
                return (True, False, info)
            return (False, False, info)

        result = self.wait_until(
            probe=probe,
            aspects=aspects,
            description="DaemonSet '{}' readiness".format(name),
        )
        return result


__all__ = ["DaemonSetPrimitive", "DAEMONSET_PLURAL"]
