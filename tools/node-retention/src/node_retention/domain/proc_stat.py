"""The identity fields of a Linux proc stat record, independent of filesystem access."""

from dataclasses import dataclass


@dataclass(frozen=True)
class ProcIdentity:
    pid: int
    state: str
    flags: int
    start_ticks: int

    @property
    def linkless(self) -> bool:
        return self.state == "Z" or bool(self.flags & 0x00200000)


def parse_proc_stat(text: str) -> ProcIdentity:
    end = text.rfind(")")
    if end < 0:
        raise ValueError("missing proc stat command terminator")
    fields = text[end + 2:].split()
    try:
        pid = int(text[:text.index("(")].strip())
        state, flags, started = fields[0], int(fields[6]), int(fields[19])
    except (ValueError, IndexError) as exc:
        raise ValueError("invalid or incomplete proc stat identity") from exc
    if pid < 1 or len(state) != 1 or flags < 0 or started < 0:
        raise ValueError("invalid proc stat identity")
    return ProcIdentity(pid=pid, state=state, flags=flags, start_ticks=started)
