**Router readiness during failover:** Routers taking over as primary return HTTP 503 `not_ready` instead of `standby` on completion requests while loading saved state.
