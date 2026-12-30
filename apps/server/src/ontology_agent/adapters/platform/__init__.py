"""通过只读 MCP 会话查目录、合计口径、对象与规则判断，按独立 REST 委托复核历史读取。"""

from ._objects import ObjectPage, ObjectResult, ObjectType
from .definitions import DefinitionResult, list_definitions
from .details import DefinitionDetail, DetailResult, get_definitions
from .diagnostics import SdkCall, SdkTrace
from .discovery import CatalogRef, ReadAccess, discover_tools
from .lookup import LookupPage, lookup_objects
from .measure import MeasureItem, MeasureResult, get_measure, verify_measure
from .query import Condition, LinkStep, QueryPage, query_objects
from .related_verdict import RelatedVerdictResult, call_related_verdict, reread_related_verdict
from .reread import RereadResult, reread_query
from .row_verdicts import call_row_verdicts
from .rule import RuleResult, get_rule
from .search import SearchHit, SearchMatch, SearchResult, search_definitions
from .transport import ReadConnection, open_read_access
from .verdict import VerdictResult, call_verdict, reread_verdict

__all__ = (
    "CatalogRef", "Condition", "DefinitionDetail", "DefinitionResult", "DetailResult", "LinkStep", "ReadAccess",
    "LookupPage", "MeasureItem", "MeasureResult", "ObjectPage", "ObjectResult", "ObjectType", "QueryPage",
    "SearchHit", "SearchMatch", "SearchResult",
    "ReadConnection", "RereadResult", "RuleResult", "SdkCall", "SdkTrace", "open_read_access", "reread_query",
    "discover_tools", "get_definitions", "get_measure", "verify_measure", "get_rule", "list_definitions",
    "lookup_objects", "query_objects",
    "search_definitions", "VerdictResult", "call_verdict", "call_row_verdicts", "reread_verdict",
    "RelatedVerdictResult", "call_related_verdict", "reread_related_verdict",
)
