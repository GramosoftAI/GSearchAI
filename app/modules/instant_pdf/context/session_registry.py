"""Ownership registry mapping (tenant_id, user_id, agent_id) and session_id to active doc_ids."""

from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple


SessionKey = Tuple[str, str, str]  # (tenant_id, user_id, session_id)
AgentKey = Tuple[str, str, str]    # (tenant_id, user_id, agent_id)


class SessionRegistry:
    """Tracks document ownership across agent conversations with strict tenant/user/agent isolation."""

    def __init__(self) -> None:
        self._sessions: Dict[SessionKey, List[str]] = defaultdict(list)
        self._agents: Dict[AgentKey, List[str]] = defaultdict(list)
        self._doc_owner: Dict[str, Tuple[str, str, str, str]] = {}  # doc_id -> (tenant, user, agent, session)

    def register(
        self,
        tenant_id: str,
        user_id: str,
        session_id: str,
        doc_id: str,
        agent_id: str = "default",
    ) -> None:
        t, u, a, s = str(tenant_id), str(user_id), str(agent_id or "default"), str(session_id)
        s_key: SessionKey = (t, u, s)
        a_key: AgentKey = (t, u, a)
        if doc_id not in self._sessions[s_key]:
            self._sessions[s_key].append(doc_id)
        if doc_id not in self._agents[a_key]:
            self._agents[a_key].append(doc_id)
        self._doc_owner[doc_id] = (t, u, a, s)

    def get_doc_ids(self, tenant_id: str, user_id: str, session_id: str) -> List[str]:
        s_key: SessionKey = (str(tenant_id), str(user_id), str(session_id))
        return list(self._sessions.get(s_key, []))

    def get_agent_doc_ids(self, tenant_id: str, user_id: str, agent_id: str) -> List[str]:
        a_key: AgentKey = (str(tenant_id), str(user_id), str(agent_id or "default"))
        return list(self._agents.get(a_key, []))

    def verify_ownership(
        self,
        doc_id: str,
        tenant_id: str,
        user_id: str,
        session_id: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> bool:
        owner = self._doc_owner.get(doc_id)
        if owner is None:
            return False
        if owner[0] != str(tenant_id) or owner[1] != str(user_id):
            return False
        if agent_id is not None and owner[2] != str(agent_id):
            return False
        if session_id is not None and owner[3] != str(session_id):
            return False
        return True

    def unregister(self, doc_id: str) -> None:
        owner = self._doc_owner.pop(doc_id, None)
        if not owner:
            return
        t, u, a, s = owner
        s_key: SessionKey = (t, u, s)
        a_key: AgentKey = (t, u, a)
        if s_key in self._sessions:
            self._sessions[s_key] = [d for d in self._sessions[s_key] if d != doc_id]
            if not self._sessions[s_key]:
                self._sessions.pop(s_key, None)
        if a_key in self._agents:
            self._agents[a_key] = [d for d in self._agents[a_key] if d != doc_id]
            if not self._agents[a_key]:
                self._agents.pop(a_key, None)

    def pop_session(self, tenant_id: str, user_id: str, session_id: str) -> List[str]:
        s_key: SessionKey = (str(tenant_id), str(user_id), str(session_id))
        doc_ids = self._sessions.pop(s_key, [])
        for doc_id in doc_ids:
            owner = self._doc_owner.pop(doc_id, None)
            if owner:
                a_key: AgentKey = (owner[0], owner[1], owner[2])
                if a_key in self._agents:
                    self._agents[a_key] = [d for d in self._agents[a_key] if d != doc_id]
                    if not self._agents[a_key]:
                        self._agents.pop(a_key, None)
        return doc_ids

    def pop_agent(self, tenant_id: str, user_id: str, agent_id: str) -> List[str]:
        a_key: AgentKey = (str(tenant_id), str(user_id), str(agent_id or "default"))
        doc_ids = self._agents.pop(a_key, [])
        for doc_id in doc_ids:
            owner = self._doc_owner.pop(doc_id, None)
            if owner:
                s_key: SessionKey = (owner[0], owner[1], owner[3])
                if s_key in self._sessions:
                    self._sessions[s_key] = [d for d in self._sessions[s_key] if d != doc_id]
                    if not self._sessions[s_key]:
                        self._sessions.pop(s_key, None)
        return doc_ids

    def all_doc_ids(self) -> Set[str]:
        return set(self._doc_owner.keys())
