"""Choose resume commands for saved panes from live conversation evidence."""

from dataclasses import dataclass
from pathlib import Path
import shlex
from typing import Mapping, Optional, Protocol, Tuple
from uuid import UUID


PaneLocation = Tuple[str, str, str]


@dataclass(frozen=True)
class Conversation:
    harness: str
    session_id: Optional[str]


@dataclass(frozen=True)
class SavedPane:
    location: PaneLocation
    foreground: str
    executable: str
    arguments: Tuple[str, ...]


class ResumeAdapter(Protocol):
    def command(self, pane: SavedPane, conversation_id: Optional[str]) -> Optional[Tuple[str, ...]]: ...


def local_session_id(value: object) -> Optional[str]:
    """Use canonical IDs for exact resume, never free-form titles or arguments."""
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value))
    except ValueError:
        return None


def rewrite_layout(
    text: str, adapters: Mapping[str, ResumeAdapter],
    conversations: Mapping[PaneLocation, Conversation],
) -> str:
    output = []
    for line in text.split("\n"):
        fields = line.split("\t")
        if len(fields) != 11 or fields[0] != "pane" or not fields[10].startswith(":"):
            output.append(line)
            continue
        try:
            words = shlex.split(fields[10][1:])
        except ValueError:
            output.append(line)
            continue
        if not words:
            output.append(line)
            continue
        location = (fields[1], fields[2], fields[5])
        pane = SavedPane(location, fields[9], Path(words[0]).name, tuple(words[1:]))
        binding = conversations.get(location)
        if binding is None:
            candidates = ((adapter, None) for adapter in adapters.values())
        elif binding.harness in adapters:
            candidates = ((adapters[binding.harness], local_session_id(binding.session_id)),)
        else:
            candidates = ()
        for adapter, session_id in candidates:
            if command := adapter.command(pane, session_id):
                fields[10] = ":" + shlex.join(command)
                break
        output.append("\t".join(fields))
    return "\n".join(output)
