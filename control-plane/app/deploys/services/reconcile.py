"""Startup check: the routes are re-applied; a replica that its deploy no longer lists is removed.

A listed replica whose container is gone is not touched here: the node's next complete
report marks it dead and the reconciler restores it from the image.
"""

import logging
from collections.abc import Callable

from app.agents.client import Agents
from app.apps.services.facade import AppsFacade
from app.deploys.repositories.deploys import ACTIVE_STATUSES
from app.deploys.repositories.replicas import replica_id
from app.deploys.services.routing import current_routes, routing_state
from app.deploys.services.runner import list_replicas_by_node, remove_replica_quietly
from app.deploys.uow import DeploysUoW
from app.ingress.routes import RouteApplyError, RouteWriter
from app.nodes.services.facade import NodesFacade

logger = logging.getLogger(__name__)


async def reapply_routes_at_startup(
    uow_factory: Callable[[], DeploysUoW],
    routes: RouteWriter,
    nodes: NodesFacade,
    apps: AppsFacade,
) -> None:
    """Re-apply the routes of the running deploys.

    The sidecar's routes may predate a wiped node or database. Node health is not judged
    here: nodes that have not reported yet look unhealthy, and the node monitor corrects
    the routes once it has seen them. A replica whose container is gone stays listed until
    the heartbeat marks it dead.
    """
    async with routes.lock:
        async with uow_factory() as uow:
            desired = await current_routes(uow, nodes, ignore_health=True)
        try:
            desired, stopped = await routing_state(apps, desired)
            gen = routes.apply(desired, stopped)
            await routes.wait_applied(gen)
        except (RouteApplyError, TimeoutError) as e:
            logger.warning("startup check: route update failed: %r", e)


async def remove_orphan_replicas(
    agents: Agents, uow_factory: Callable[[], DeploysUoW]
) -> list[tuple[str, str]]:
    """Garbage collection: remove replicas that no live deploy lists.

    Kept: the replicas a running deploy lists, and every replica of a deploy still in flight
    (`queued`, `building`, `starting`; a resumed deploy reuses them). Everything else goes:
    replicas of finished or deleted deploys, and extras of a running deploy (a scale-down
    whose removal failed). A node that does not answer is skipped. Returns (node, replica_id)
    of what was removed.
    """
    by_node, _ = await list_replicas_by_node(agents)
    async with uow_factory() as uow:
        status = {d.id: d.status for d in await uow.deploys.list_all()}
        listed = {r.id for r in await uow.replicas.list_all_running()}

    removed: list[tuple[str, str]] = []
    for node, replicas in by_node.items():
        for replica in replicas:
            deploy_id, sep, index = replica.replica_id.rpartition("-r")
            if not sep or not index.isdigit() or replica.replica_id != replica_id(deploy_id, int(index)):
                continue  # not a name we create
            state = status.get(deploy_id)
            if state in ACTIVE_STATUSES or (
                state == "running" and replica.replica_id in listed
            ):
                continue
            logger.warning(
                "replica %s on %s has no live deploy (%s), removing",
                replica.replica_id,
                node,
                state or "no row",
            )
            if await remove_replica_quietly(agents, node, replica.replica_id):
                removed.append((node, replica.replica_id))
    return removed
