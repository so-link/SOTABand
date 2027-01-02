from dataclasses import dataclass

from core.scheme.models import AnyScheme


@dataclass(frozen=True)
class MatchResult:
    code: str
    scheme: AnyScheme | None = None

    @property
    def allowed(self):
        return self.scheme is not None


class SchemeMatcher:
    def __init__(self, schemes):
        self.schemes = tuple(s for s in schemes if s.enabled and s.trigger_types)

    def match(self, trigger_type):
        matches = [s for s in self.schemes if trigger_type in s.trigger_types]
        if len(matches) == 1:
            return MatchResult("OK", matches[0])
        return MatchResult("AMBIGUOUS_SCHEME" if matches else "NO_MATCHING_SCHEME")
