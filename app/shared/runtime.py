"""Shared runtime primitives for graph execution and status handling.

These utilities handle common concerns that are shared between campaign and article domains:
- Checkpointing and background execution
- Status translation and polling
- Decision handling and routing
- Common error handling

Both domain-specific API routes use these primitives to maintain consistent
execution semantics.
"""

from typing import Optional, Dict, Any
from enum import Enum


class WorkflowStatus(str, Enum):
    """Workflow execution status values (shared across domains)."""
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class DecisionType(str, Enum):
    """Common decision types from interrupted workflows."""
    APPROVE = "approve"
    EDIT = "edit"
    REANALYZE = "reanalyze"
    CANCEL = "cancel"
    RETRY = "retry"


class GraphGate:
    """Common interface for graph decision gates (credits, approval, etc)."""
    
    def __init__(self, passed: bool, reason: Optional[str] = None, data: Optional[dict] = None):
        """
        Initialize a gate result.
        
        Args:
            passed: Whether the gate condition was met
            reason: Optional explanation if gate did not pass
            data: Optional additional gate data
        """
        self.passed = passed
        self.reason = reason
        self.data = data or {}
    
    def to_dict(self) -> dict:
        """Convert to dict representation."""
        return {
            "passed": self.passed,
            "reason": self.reason,
            "data": self.data,
        }


class BackgroundRunner:
    """Common interface for running graphs in the background.
    
    Wraps LangGraph execution with checkpoint persistence and status tracking.
    Used by both /api/ai/automations and /api/ai/articles endpoints.
    """
    
    def __init__(self, graph_instance: Any, checkpointer: Any):
        """
        Initialize runner.
        
        Args:
            graph_instance: Compiled LangGraph graph
            checkpointer: LangGraph checkpoint storage (SQLite, memory, etc)
        """
        self.graph = graph_instance
        self.checkpointer = checkpointer
    
    def invoke_async(self, thread_id: str, initial_input: dict) -> dict:
        """
        Start a graph execution in the background.
        
        Args:
            thread_id: Unique identifier for this execution
            initial_input: Initial state to pass to graph
            
        Returns:
            Status dict with thread_id and initial status
        """
        raise NotImplementedError("Subclasses must implement invoke_async")
    
    def get_status(self, thread_id: str) -> dict:
        """
        Get current execution status.
        
        Args:
            thread_id: Thread identifier
            
        Returns:
            Status dict with current state, last node, etc.
        """
        raise NotImplementedError("Subclasses must implement get_status")
    
    def send_decision(self, thread_id: str, decision: str, data: Optional[dict] = None) -> dict:
        """
        Resume an interrupted workflow with a decision.
        
        Args:
            thread_id: Thread identifier
            decision: Decision keyword (approve, edit, cancel, etc)
            data: Optional decision payload
            
        Returns:
            Updated status dict
        """
        raise NotImplementedError("Subclasses must implement send_decision")


class StatusTranslator:
    """Translates internal graph status to API response format.
    
    Handles domain-specific status transitions while maintaining
    consistent external API contract.
    """
    
    @staticmethod
    def to_api_status(internal_status: str) -> str:
        """
        Convert internal status to API response status.
        
        Args:
            internal_status: Status from graph execution
            
        Returns:
            Status for API response
        """
        status_map = {
            "running": WorkflowStatus.RUNNING,
            "interrupted": WorkflowStatus.INTERRUPTED,
            "completed": WorkflowStatus.COMPLETED,
            "failed": WorkflowStatus.FAILED,
            "cancelled": WorkflowStatus.CANCELLED,
        }
        return status_map.get(internal_status, WorkflowStatus.RUNNING)
    
    @staticmethod
    def build_status_response(
        thread_id: str,
        status: str,
        current_node: Optional[str] = None,
        data: Optional[dict] = None,
        error: Optional[str] = None,
    ) -> dict:
        """
        Build standard API status response.
        
        Args:
            thread_id: Workflow thread identifier
            status: Current status
            current_node: Current graph node (if interrupted)
            data: Current state data
            error: Error message if applicable
            
        Returns:
            Dict ready for JSON response
        """
        response = {
            "thread_id": thread_id,
            "status": StatusTranslator.to_api_status(status),
        }
        
        if current_node:
            response["current_node"] = current_node
        
        if data:
            response["data"] = data
        
        if error:
            response["error"] = error
        
        return response


class DecisionHandler:
    """Translates API decisions to graph input format.
    
    Handles domain-specific decision types while maintaining
    consistent decision routing in both graphs.
    """
    
    @staticmethod
    def parse_decision(decision: str) -> dict:
        """
        Parse decision keyword to graph input.
        
        Args:
            decision: Decision from API (approve, edit, cancel, etc)
            
        Returns:
            Dict ready to send to graph interrupt
        """
        return {"decision": decision}
    
    @staticmethod
    def merge_decision_data(decision_dict: dict, extra_data: Optional[dict] = None) -> dict:
        """
        Merge decision keyword with additional data.
        
        Args:
            decision_dict: Base decision dict
            extra_data: Optional additional fields
            
        Returns:
            Merged decision payload
        """
        result = decision_dict.copy()
        if extra_data:
            result.update(extra_data)
        return result


__all__ = [
    "WorkflowStatus",
    "DecisionType",
    "GraphGate",
    "BackgroundRunner",
    "StatusTranslator",
    "DecisionHandler",
]
