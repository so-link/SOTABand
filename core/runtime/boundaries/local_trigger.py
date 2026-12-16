from core.scheme.matcher import SchemeMatcher


class LocalObservationTrigger:
    def __init__(self, manager, schemes):
        self.manager = manager
        self.matcher = SchemeMatcher(schemes)

    def submit(self, observation):
        if (
            not isinstance(observation, dict)
            or any(
                not isinstance(observation.get(k), str) or not observation[k].strip()
                for k in ("observation_id", "type")
            )
            or not isinstance(observation.get("detections"), list)
            or not observation["detections"]
            or not all(isinstance(d, dict) for d in observation["detections"])
        ):
            return {"accepted": False, "code": "INVALID_OBSERVATION"}
        oid = observation["observation_id"]
        previous = self.manager.store.by_observation(oid)
        if previous:
            self.manager.record_audit("trigger_rejected", previous, code="DUPLICATE_REQUEST")
            return {"accepted": False, "code": "DUPLICATE_REQUEST", **previous.model_dump()}
        match = self.matcher.match(observation["type"])
        if not match.allowed:
            self.manager.record_audit("trigger_rejected", observation_id=oid, code=match.code)
            return {"accepted": False, "code": match.code}
        try:
            m = self.manager.create(match.scheme, observation["type"], observation_id=oid)
        except RuntimeError as exc:
            return {"accepted": False, "code": str(exc)}
        return {"accepted": True, "code": "OK", **m.model_dump()}
