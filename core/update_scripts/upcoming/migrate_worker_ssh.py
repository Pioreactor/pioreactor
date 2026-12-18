# -*- coding: utf-8 -*-
"""One pass over the leader's inventory, including inactive workers."""
from pioreactor.cluster_management import get_workers_in_inventory
from pioreactor.exc import SSHError
from pioreactor.utils.networking import resolve_to_address
from pioreactor.whoami import get_unit_name
from pioreactor.worker_ssh import secure_worker_ssh

leader = get_unit_name()
for worker in get_workers_in_inventory():
    if worker == leader:
        continue
    try:
        secure_worker_ssh(worker, resolve_to_address(worker), leader)
    except SSHError as error:
        print(f"Warning: could not confirm key-only SSH on {worker}: {error}", flush=True)
