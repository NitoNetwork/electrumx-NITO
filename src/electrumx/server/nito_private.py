# Copyright (c) 2026, the ElectrumX-NITO authors
#
# All rights reserved.
#
# See the file "LICENCE" for information about the copyright
# and warranty status of this software.

'''Compact public index for Nito v4 private actions.

The index stores only public compact action data needed by light clients.
Seeds, spending keys and full viewing keys must stay client-side.
'''

from dataclasses import dataclass
from struct import Struct
from typing import Dict, List, Optional, Sequence, Union

from electrumx.lib.hash import hash_to_hex_str
from electrumx.lib.util import pack_varbytes


ACTION_PREFIX = b'QB'
NULLIFIER_PREFIX = b'QN'
COMMITMENT_PREFIX = b'QC'
STATE_KEY = b'QS'

# The two CompactSize lengths in a schema 2 record are always one byte.
# Check both markers and the version before exposing any decoded fields.
_STORED_ACTION = Struct('>IIHQBB32s32s32s32sB32sB52s')


@dataclass(frozen=True, slots=True)
class PrivateAction:
    height: int
    tx_hash: bytes
    tx_position: int
    action_position: int
    action_version: int
    nullifier: bytes
    cmx: bytes
    ephemeral_key: bytes
    compact_ciphertext: bytes
    view_tag: int
    anchor: bytes
    commitment_index: Optional[int] = None


def pack_u16(value: int) -> bytes:
    return value.to_bytes(2, 'big')


def pack_u32(value: int) -> bytes:
    return value.to_bytes(4, 'big')


def pack_u64(value: int) -> bytes:
    return value.to_bytes(8, 'big')


def unpack_u16(raw: bytes) -> int:
    return int.from_bytes(raw, 'big')


def unpack_u32(raw: bytes) -> int:
    return int.from_bytes(raw, 'big')


def unpack_u64(raw: bytes) -> int:
    return int.from_bytes(raw, 'big')


def action_key_at(height, tx_position, action_position):
    return ACTION_PREFIX + pack_u32(height) + pack_u32(tx_position) + pack_u16(action_position)


def action_key(action: PrivateAction) -> bytes:
    return action_key_at(action.height, action.tx_position, action.action_position)


def serialize_action(action: PrivateAction) -> bytes:
    assert action.commitment_index is not None
    header = (
        pack_u32(action.height) +
        pack_u32(action.tx_position) +
        pack_u16(action.action_position) +
        pack_u64(action.commitment_index) +
        bytes([action.action_version, action.view_tag]) +
        action.tx_hash +
        action.nullifier +
        action.cmx +
        action.anchor
    )
    return header + pack_varbytes(action.ephemeral_key) + pack_varbytes(action.compact_ciphertext)


def unpack_action(raw: bytes) -> tuple:
    """Validate a stored action and return fields in PrivateAction constructor order."""
    if len(raw) != _STORED_ACTION.size:
        raise ValueError('invalid stored Nito action length')
    (height, tx_position, action_position, commitment_index, version, tag,
     tx_hash, nullifier, cmx, anchor, key_size, ephemeral_key,
     ciphertext_size, ciphertext) = _STORED_ACTION.unpack(raw)
    if version != 1 or key_size != 32 or ciphertext_size != 52:
        raise ValueError('invalid stored Nito action version or field length')
    return (height, tx_hash, tx_position, action_position, version, nullifier,
            cmx, ephemeral_key, ciphertext, tag, anchor, commitment_index)


def deserialize_action(raw: bytes) -> PrivateAction:
    return PrivateAction(*unpack_action(raw))


def action_to_rpc(action: PrivateAction) -> Dict[str, Union[int, str]]:
    return {
        'height': action.height,
        'txid': hash_to_hex_str(action.tx_hash),
        'tx_position': action.tx_position,
        'action_position': action.action_position,
        'commitment_index': action.commitment_index,
        'action_version': action.action_version,
        'nullifier': action.nullifier.hex(),
        'cmx': action.cmx.hex(),
        'ephemeral_key': action.ephemeral_key.hex(),
        'compact_ciphertext': action.compact_ciphertext.hex(),
        'view_tag': action.view_tag,
        'anchor': action.anchor.hex(),
    }


def collect_block_actions(height: int, txs: Sequence) -> List[PrivateAction]:
    actions = []
    for tx_position, tx in enumerate(txs):
        private_effects = getattr(tx, 'private_effects', None)
        if not private_effects:
            continue
        for action_position, action in enumerate(private_effects.actions):
            actions.append(PrivateAction(
                height=height,
                tx_hash=tx.txid,
                tx_position=tx_position,
                action_position=action_position,
                action_version=action.version,
                nullifier=action.nullifier,
                cmx=action.cmx,
                ephemeral_key=action.ephemeral_key,
                compact_ciphertext=action.compact_ciphertext,
                view_tag=action.view_tag,
                anchor=private_effects.anchor,
            ))
    return actions
