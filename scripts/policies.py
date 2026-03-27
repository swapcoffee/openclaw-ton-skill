#!/usr/bin/env python3
"""
OpenClaw TON Skill — Policy Engine & Safety System

Implements issue #18:
- Default dry-run mode (build tx plan + estimates, require explicit execution)
- Policy gates for high-risk actions (spend, approve, stake, bridge, withdraw)
- Audit trail (inputs → decision → action → tx hash/receipt)
- Allowlist/denylist for tokens, contracts, and max-amount limits

Usage:
    from policies import PolicyEngine, ActionType, RiskLevel

    engine = PolicyEngine()
    result = engine.check_action(ActionType.SWAP, {"token_in": "USDT", "amount": 100})
    if result.allowed:
        engine.execute(action)
    else:
        print(f"Blocked: {result.reason}")
"""

import json
import time
import uuid
from pathlib import Path
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field, asdict
from enum import Enum
from datetime import datetime

script_dir = Path(__file__).parent
import sys
sys.path.insert(0, str(script_dir))

from utils import load_config, save_config, ensure_skill_dir  # noqa: E402


# =============================================================================
# Types & Enums
# =============================================================================


class ActionType(Enum):
    """Types of actions with different risk levels."""
    TRANSFER = "transfer"           # Low risk - simple transfer
    SWAP = "swap"                   # Medium risk - DEX swap
    YIELD_DEPOSIT = "yield_deposit" # High risk - adding liquidity
    YIELD_WITHDRAW = "yield_withdraw"  # High risk - removing liquidity
    STAKE = "stake"                 # High risk - staking tokens
    UNSTAKE = "unstake"             # High risk - unstaking
    NFT_BUY = "nft_buy"             # Medium risk - buying NFT
    NFT_SELL = "nft_sell"           # Medium risk - selling NFT
    NFT_TRANSFER = "nft_transfer"   # Low-Medium risk
    APPROVE = "approve"             # High risk - token approval
    BRIDGE = "bridge"               # Critical risk - cross-chain
    UNKNOWN = "unknown"


class RiskLevel(Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Decision(Enum):
    ALLOWED = "allowed"
    BLOCKED = "blocked"
    PROMPT = "prompt"  # Needs user confirmation


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class PolicyResult:
    decision: Decision
    reason: str
    requires_confirmation: bool = False
    dry_run: bool = True
    tx_plan: Optional[Dict[str, Any]] = None
    warnings: List[str] = field(default_factory=list)


@dataclass
class AuditEntry:
    """Single entry in the audit trail."""
    entry_id: str
    timestamp: str
    action_type: str
    action_details: Dict[str, Any]
    risk_level: str
    decision: str
    reason: str
    user_confirmed: Optional[bool] = None
    tx_hash: Optional[str] = None
    dry_run: bool = True
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


# =============================================================================
# Policy Engine
# =============================================================================


class PolicyEngine:
    """
    Policy engine for TON operations.

    Implements:
    - Dry-run by default (set dry_run=False to execute)
    - Risk-based policy gates
    - Allowlist/denylist for tokens and contracts
    - Max-amount limits per action type
    - Audit trail for all actions
    """

    # Risk thresholds
    RISK_THRESHOLDS = {
        ActionType.TRANSFER: RiskLevel.LOW,
        ActionType.SWAP: RiskLevel.MEDIUM,
        ActionType.YIELD_DEPOSIT: RiskLevel.HIGH,
        ActionType.YIELD_WITHDRAW: RiskLevel.HIGH,
        ActionType.STAKE: RiskLevel.HIGH,
        ActionType.UNSTAKE: RiskLevel.HIGH,
        ActionType.NFT_BUY: RiskLevel.MEDIUM,
        ActionType.NFT_SELL: RiskLevel.MEDIUM,
        ActionType.NFT_TRANSFER: RiskLevel.LOW,
        ActionType.APPROVE: RiskLevel.CRITICAL,
        ActionType.BRIDGE: RiskLevel.CRITICAL,
        ActionType.UNKNOWN: RiskLevel.HIGH,
    }

    def __init__(self, config: Optional[dict] = None):
        self.config = config or load_config()
        self.policies = self.config.get("policies", {})
        self._ensure_defaults()

    def _ensure_defaults(self):
        """Ensure policy defaults are set."""
        if "emulation_mode" not in self.policies:
            self.policies["emulation_mode"] = "all"  # all, threshold, selective, none
        if "require_confirmation" not in self.policies:
            self.policies["require_confirmation"] = True
        if "allowlist" not in self.policies:
            self.policies["allowlist"] = {"tokens": [], "contracts": []}
        if "denylist" not in self.policies:
            self.policies["denylist"] = {"tokens": [], "contracts": []}
        if "max_amounts" not in self.policies:
            self.policies["max_amounts"] = {}
        if "audit_trail" not in self.policies:
            self.policies["audit_trail"] = True

    @property
    def emulation_mode(self) -> str:
        """Current emulation mode: all, threshold, selective, none."""
        return self.policies.get("emulation_mode", "all")

    @property
    def is_dry_run(self) -> bool:
        """Whether actions should run in dry-run mode by default."""
        return self.emulation_mode != "none"

    def check_action(
        self,
        action_type: ActionType,
        details: Dict[str, Any],
        dry_run: Optional[bool] = None,
    ) -> PolicyResult:
        """
        Check if an action is allowed under current policies.

        Args:
            action_type: Type of action being performed
            details: Action details (token addresses, amounts, etc.)
            dry_run: Override dry-run mode (None = use default)

        Returns:
            PolicyResult with decision and details
        """
        # Determine if this is a dry-run
        run_dry = dry_run if dry_run is not None else self.is_dry_run

        # Check denylist first
        denied = self._check_denylist(action_type, details)
        if denied:
            self._log_audit(action_type, details, Decision.BLOCKED, denied)
            return PolicyResult(
                decision=Decision.BLOCKED,
                reason=denied,
                dry_run=run_dry,
            )

        # Check allowlist (if non-empty, only allow listed items)
        allowed = self._check_allowlist(action_type, details)
        if allowed is not None and not allowed:
            msg = "Token/contract not in allowlist"
            self._log_audit(action_type, details, Decision.BLOCKED, msg)
            return PolicyResult(
                decision=Decision.BLOCKED,
                reason=msg,
                dry_run=run_dry,
            )

        # Check max amount limits
        over_limit = self._check_max_amount(action_type, details)
        if over_limit:
            self._log_audit(action_type, details, Decision.PROMPT, over_limit)
            return PolicyResult(
                decision=Decision.PROMPT,
                reason=over_limit,
                requires_confirmation=True,
                dry_run=run_dry,
                warnings=[over_limit],
            )

        # Get risk level and check policy gates
        risk = self.RISK_THRESHOLDS.get(action_type, RiskLevel.MEDIUM)
        risk_msg = self._check_risk_gate(action_type, risk, details)

        if risk_msg:
            self._log_audit(action_type, details, Decision.PROMPT, risk_msg)
            return PolicyResult(
                decision=Decision.PROMPT,
                reason=risk_msg,
                requires_confirmation=True,
                dry_run=run_dry,
                warnings=[f"High-risk action: {risk_msg}"],
            )

        # Build tx plan for dry-run display
        tx_plan = self._build_tx_plan(action_type, details) if run_dry else None

        # Default: allow with confirmation for medium+ risk
        if risk in (RiskLevel.MEDIUM, RiskLevel.HIGH, RiskLevel.CRITICAL):
            decision = Decision.PROMPT
            requires_conf = True
            reason = f"{risk.value.title()} risk action: {action_type.value}"
        else:
            decision = Decision.ALLOWED
            requires_conf = self.policies.get("require_confirmation", True)
            reason = "Action allowed"

        self._log_audit(action_type, details, decision, reason)
        return PolicyResult(
            decision=decision,
            reason=reason,
            requires_confirmation=requires_conf,
            dry_run=run_dry,
            tx_plan=tx_plan,
        )

    def _check_denylist(self, action_type: ActionType, details: Dict) -> Optional[str]:
        """Check if action involves denylisted tokens/contracts."""
        denylist = self.policies.get("denylist", {})
        denied_tokens = set(d.get("symbol", "").upper() for d in denylist.get("tokens", []))
        denied_contracts = set(d.get("address", "").lower() for d in denylist.get("contracts", []))

        token = details.get("token_in", details.get("token_out", "")).upper()
        contract = details.get("contract_address", details.get("pool_address", "")).lower()
        from_addr = details.get("to_address", "").lower()

        if token in denied_tokens:
            return f"Token {token} is on denylist"
        if contract and contract in denied_contracts:
            return f"Contract {contract[:8]}... is on denylist"
        if from_addr and from_addr in denied_contracts:
            return f"Target address {from_addr[:8]}... is on denylist"
        return None

    def _check_allowlist(self, action_type: ActionType, details: Dict) -> Optional[bool]:
        """
        Check if action involves allowed tokens/contracts.
        Returns None if no allowlist restriction, True if allowed, False if blocked.
        """
        allowlist = self.policies.get("allowlist", {})
        allowed_tokens = [d.get("symbol", "").upper() for d in allowlist.get("tokens", [])]
        allowed_contracts = [d.get("address", "").lower() for d in allowlist.get("contracts", [])]

        # If allowlist is empty, no restriction
        if not allowed_tokens and not allowed_contracts:
            return None

        token = details.get("token_in", details.get("token_out", "")).upper()
        contract = details.get("contract_address", details.get("pool_address", "")).lower()

        if allowed_tokens and token not in allowed_tokens:
            return False
        if allowed_contracts and contract and contract not in allowed_contracts:
            return False
        return True

    def _check_max_amount(self, action_type: ActionType, details: Dict) -> Optional[str]:
        """Check if amount exceeds configured limits."""
        max_amounts = self.policies.get("max_amounts", {})

        # Map action type to limit key
        limit_keys = {
            ActionType.TRANSFER: "transfer_ton",
            ActionType.SWAP: "swap_usd",
            ActionType.YIELD_DEPOSIT: "deposit_usd",
            ActionType.YIELD_WITHDRAW: "withdraw_usd",
            ActionType.STAKE: "stake_ton",
            ActionType.NFT_BUY: "nft_price_usd",
        }

        key = limit_keys.get(action_type)
        if not key:
            return None

        limit = max_amounts.get(key)
        if not limit:
            return None

        amount = details.get("amount", details.get("amount_usd", 0))
        symbol = details.get("token_in", details.get("token", "TON"))

        # Simple comparison (in real impl, would convert to USD)
        if amount and amount > limit:
            return f"Amount {amount} {symbol} exceeds limit {limit}"

        return None

    def _check_risk_gate(self, action_type: ActionType, risk: RiskLevel, details: Dict) -> Optional[str]:
        """Check if action passes risk gate based on emulation mode."""
        mode = self.emulation_mode

        if mode == "none":
            return None  # No restrictions

        if mode == "all":
            # Everything is dry-run, but not blocked
            return None

        if mode == "threshold":
            threshold = self.policies.get("threshold_ton", 10)
            amount = details.get("amount", 0)
            if amount >= threshold:
                return f"Amount {amount} TON exceeds threshold {threshold} — confirmation required"
            return None

        if mode == "selective":
            high_risk = {ActionType.SWAP, ActionType.YIELD_DEPOSIT, ActionType.YIELD_WITHDRAW}
            if action_type in high_risk:
                return f"Selective mode: {action_type.value} requires confirmation"
            return None

        return None

    def _build_tx_plan(self, action_type: ActionType, details: Dict) -> Dict[str, Any]:
        """Build a human-readable transaction plan for dry-run display."""
        return {
            "action": action_type.value,
            "summary": self._get_action_summary(action_type, details),
            "params": details,
            "risk": self.RISK_THRESHOLDS.get(action_type, RiskLevel.MEDIUM).value,
            "note": "Dry-run — no transaction sent. Set dry_run=False to execute.",
        }

    def _get_action_summary(self, action_type: ActionType, details: Dict) -> str:
        """Generate human-readable action summary."""
        summaries = {
            ActionType.TRANSFER: f"Transfer {details.get('amount', '?')} {details.get('token', 'TON')} to {details.get('to_address', '?')[:8]}...",
            ActionType.SWAP: f"Swap {details.get('amount_in', '?')} {details.get('token_in', '?')} → {details.get('amount_out', '?')} {details.get('token_out', '?')}",
            ActionType.YIELD_DEPOSIT: f"Deposit {details.get('amount', '?')} into yield pool {details.get('pool_address', '?')[:8]}...",
            ActionType.YIELD_WITHDRAW: f"Withdraw from yield pool {details.get('pool_address', '?')[:8]}...",
            ActionType.STAKE: f"Stake {details.get('amount', '?')} TON",
            ActionType.UNSTAKE: f"Unstake {details.get('amount', '?')} TON",
            ActionType.NFT_BUY: f"Buy NFT #{details.get('nft_id', '?')} for {details.get('price', '?')} TON",
            ActionType.NFT_SELL: f"Sell NFT #{details.get('nft_id', '?')} for {details.get('price', '?')} TON",
            ActionType.BRIDGE: f"Bridge {details.get('amount', '?')} {details.get('token', '?')} to {details.get('target_chain', '?')}",
        }
        return summaries.get(action_type, f"Action: {action_type.value}")

    def _log_audit(
        self,
        action_type: ActionType,
        details: Dict,
        decision: Decision,
        reason: str,
        user_confirmed: Optional[bool] = None,
        tx_hash: Optional[str] = None,
        error: Optional[str] = None,
    ):
        """Log an action to the audit trail."""
        if not self.policies.get("audit_trail", True):
            return

        entry = AuditEntry(
            entry_id=str(uuid.uuid4())[:8],
            timestamp=datetime.utcnow().isoformat() + "Z",
            action_type=action_type.value,
            action_details={k: v for k, v in details.items() if k not in ("password", "private_key", "mnemonic")},
            risk_level=self.RISK_THRESHOLDS.get(action_type, RiskLevel.MEDIUM).value,
            decision=decision.value,
            reason=reason,
            user_confirmed=user_confirmed,
            tx_hash=tx_hash,
            dry_run=self.is_dry_run,
            error=error,
        )

        audit_path = ensure_skill_dir() / "audit_trail.jsonl"
        try:
            with open(audit_path, "a") as f:
                f.write(json.dumps(entry.to_dict()) + "\n")
        except Exception as e:
            print(f"[PolicyEngine] Failed to write audit entry: {e}")

    def execute(
        self,
        action_type: ActionType,
        details: Dict[str, Any],
        confirmed: bool = False,
    ) -> PolicyResult:
        """
        Execute an action through the policy engine.

        Args:
            action_type: Type of action
            details: Action parameters
            confirmed: Whether user confirmed the action

        Returns:
            PolicyResult with execution status
        """
        result = self.check_action(action_type, details)

        if result.decision == Decision.BLOCKED:
            return result

        if result.requires_confirmation and not confirmed:
            return result

        # Log confirmed execution
        self._log_audit(
            action_type, details, Decision.ALLOWED,
            f"Executed (confirmed={confirmed})",
            user_confirmed=confirmed,
        )

        return result

    # =========================================================================
    # Policy Configuration
    # =========================================================================

    def set_emulation_mode(self, mode: str) -> bool:
        """Set emulation mode: all, threshold, selective, none."""
        valid = {"all", "threshold", "selective", "none"}
        if mode not in valid:
            return False
        self.policies["emulation_mode"] = mode
        self.config["policies"] = self.policies
        return save_config(self.config)

    def add_to_allowlist(self, category: str, entry: Dict) -> bool:
        """Add item to allowlist (category: 'tokens' or 'contracts')."""
        if category not in ("tokens", "contracts"):
            return False
        if "allowlist" not in self.policies:
            self.policies["allowlist"] = {"tokens": [], "contracts": []}
        self.policies["allowlist"][category].append(entry)
        self.config["policies"] = self.policies
        return save_config(self.config)

    def add_to_denylist(self, category: str, entry: Dict) -> bool:
        """Add item to denylist (category: 'tokens' or 'contracts')."""
        if category not in ("tokens", "contracts"):
            return False
        if "denylist" not in self.policies:
            self.policies["denylist"] = {"tokens": [], "contracts": []}
        self.policies["denylist"][category].append(entry)
        self.config["policies"] = self.policies
        return save_config(self.config)

    def set_max_amount(self, key: str, amount: float) -> bool:
        """Set max amount for an action type."""
        if "max_amounts" not in self.policies:
            self.policies["max_amounts"] = {}
        self.policies["max_amounts"][key] = amount
        self.config["policies"] = self.policies
        return save_config(self.config)

    def get_audit_trail(self, limit: int = 50) -> List[AuditEntry]:
        """Get recent audit trail entries."""
        audit_path = ensure_skill_dir() / "audit_trail.jsonl"
        if not audit_path.exists():
            return []

        entries = []
        try:
            with open(audit_path) as f:
                for line in f:
                    line = line.strip()
                    if line:
                        entries.append(AuditEntry(**json.loads(line)))
        except Exception:
            pass

        return entries[-limit:]


def main():
    """CLI for policy management."""
    import argparse

    parser = argparse.ArgumentParser(description="TON Skill Policy Management")
    sub = parser.add_subparsers(dest="cmd")

    # Show status
    sub.add_parser("status", help="Show current policy status")

    # Set emulation mode
    mode = sub.add_parser("set-mode", help="Set emulation mode")
    mode.add_argument("mode", choices=["all", "threshold", "selective", "none"])

    # Allowlist/denylist
    allow = sub.add_parser("allow", help="Add to allowlist")
    allow.add_argument("category", choices=["token", "contract"])
    allow.add_argument("--symbol", help="Token symbol")
    allow.add_argument("--address", help="Contract address")
    allow.add_argument("--name", help="Friendly name")

    deny = sub.add_parser("deny", help="Add to denylist")
    deny.add_argument("category", choices=["token", "contract"])
    deny.add_argument("--symbol", help="Token symbol")
    deny.add_argument("--address", help="Contract address")
    deny.add_argument("--name", help="Friendly name")

    # Max amount
    limit = sub.add_parser("limit", help="Set max amount")
    limit.add_argument("key", help="Limit key (e.g. swap_usd, transfer_ton)")
    limit.add_argument("amount", type=float)

    # Audit trail
    audit = sub.add_parser("audit", help="Show audit trail")
    audit.add_argument("--limit", type=int, default=20)

    args = parser.parse_args()
    engine = PolicyEngine()

    if args.cmd == "status":
        print(f"Emulation mode: {engine.emulation_mode}")
        print(f"Dry-run: {engine.is_dry_run}")
        print(f"Require confirmation: {engine.policies.get('require_confirmation')}")
        print(f"Allowlist tokens: {engine.policies.get('allowlist', {}).get('tokens', [])}")
        print(f"Denylist tokens: {engine.policies.get('denylist', {}).get('tokens', [])}")
        print(f"Max amounts: {engine.policies.get('max_amounts', {})}")

    elif args.cmd == "set-mode":
        ok = engine.set_emulation_mode(args.mode)
        print(f"Emulation mode set to {args.mode}: {'OK' if ok else 'FAILED'}")

    elif args.cmd == "allow":
        category = "tokens" if args.category == "token" else "contracts"
        entry = {}
        if args.symbol:
            entry["symbol"] = args.symbol.upper()
        if args.address:
            entry["address"] = args.address
        if args.name:
            entry["name"] = args.name
        ok = engine.add_to_allowlist(category, entry)
        print(f"Added to allowlist: {'OK' if ok else 'FAILED'}")

    elif args.cmd == "deny":
        category = "tokens" if args.category == "token" else "contracts"
        entry = {}
        if args.symbol:
            entry["symbol"] = args.symbol.upper()
        if args.address:
            entry["address"] = args.address
        if args.name:
            entry["name"] = args.name
        ok = engine.add_to_denylist(category, entry)
        print(f"Added to denylist: {'OK' if ok else 'FAILED'}")

    elif args.cmd == "limit":
        ok = engine.set_max_amount(args.key, args.amount)
        print(f"Max amount set ({args.key}={args.amount}): {'OK' if ok else 'FAILED'}")

    elif args.cmd == "audit":
        entries = engine.get_audit_trail(args.limit)
        for e in entries:
            dry = "[DRY]" if e.dry_run else "[LIVE]"
            print(f"{dry} {e.timestamp} | {e.action_type} | {e.decision} | {e.reason}")
            if e.tx_hash:
                print(f"  tx: {e.tx_hash}")
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
