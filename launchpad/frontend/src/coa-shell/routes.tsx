// COA's route table as a fragment the Launchpad route
// table includes inside the shell. Paths are COA's own. Every page is its own chunk and the
// adapter layout is one more, so nothing of COA or Cloudscape reaches the entry chunk.
import { lazy, type ComponentType } from "react";
import { Route } from "react-router-dom";

type Kind = "source" | "ontology";

const CoaLayout = lazy(() => import("./CoaLayout").then((m) => ({ default: m.CoaLayout })));

function page<M>(load: () => Promise<M>, pick: (m: M) => ComponentType, gate?: Kind) {
  return lazy(async () => {
    const Page = pick(await load());
    if (!gate) return { default: Page };
    const { SchemaAccessGate } = await import("../coa/components/SchemaAccessGate");
    return {
      default: () => (
        <SchemaAccessGate kind={gate}>
          <Page />
        </SchemaAccessGate>
      ),
    };
  });
}

const NamespaceList = page(() => import("../coa/pages/NamespaceList"), (m) => m.NamespaceList);
const CreateNamespace = page(() => import("../coa/pages/CreateNamespace"), (m) => m.CreateNamespace);
const GetNamespace = page(() => import("../coa/pages/GetNamespace"), (m) => m.GetNamespace);
const NamespacePermissions = page(() => import("../coa/pages/NamespacePermissions"), (m) => m.NamespacePermissions);
const SourceList = page(() => import("../coa/pages/SourceList"), (m) => m.SourceList, "source");
const ConnectSource = page(() => import("../coa/pages/ConnectSource"), (m) => m.ConnectSource);
const SourceDetail = page(() => import("../coa/pages/SourceDetail"), (m) => m.SourceDetail, "source");
const TableDetail = page(() => import("../coa/pages/TableDetail"), (m) => m.TableDetail, "source");
const OntologyPage = page(() => import("../coa/pages/OntologyPage"), (m) => m.OntologyPage, "ontology");
const ProposalDetail = page(() => import("../coa/pages/ontology/induce/ProposalDetail"), (m) => m.ProposalDetailPage, "ontology");
const GraphSearch = page(() => import("../coa/pages/ontology/GraphSearch"), (m) => m.GraphSearchPage, "ontology");
const InducedOntologyDetail = page(() => import("../coa/pages/ontology/InducedOntologyDetail"), (m) => m.InducedOntologyDetailPage, "ontology");
const OntologyClassDetail = page(() => import("../coa/pages/ontology/OntologyClassDetail"), (m) => m.OntologyClassDetailPage, "ontology");
const MetricList = page(() => import("../coa/pages/MetricList"), (m) => m.MetricList);
const MetricForm = page(() => import("../coa/pages/MetricForm"), (m) => m.MetricForm);
const MetricDetail = page(() => import("../coa/pages/MetricDetail"), (m) => m.MetricDetail);
const SystemHealthPage = page(() => import("../coa/pages/SystemHealthPage"), (m) => m.SystemHealthPage);
const Playground = page(() => import("../coa/pages/Playground"), (m) => m.Playground);
const McpPage = page(() => import("../coa/pages/McpPage"), (m) => m.McpPage);
const TraceDetail = page(() => import("../coa/pages/TraceDetail"), (m) => m.TraceDetail);
const QueryHistory = page(() => import("../coa/pages/QueryHistory"), (m) => m.QueryHistory);
const QueryTraceDetail = page(() => import("../coa/pages/QueryTraceDetail"), (m) => m.QueryTraceDetail);

/** Rendered inside the Launchpad shell's route group (App.tsx). */
export function coaRoutes() {
  return (
    <Route element={<CoaLayout />}>
      <Route path="namespaces" element={<NamespaceList />} />
      <Route path="namespaces/create" element={<CreateNamespace />} />
      <Route path="namespaces/:namespaceId" element={<GetNamespace />} />
      <Route path="namespaces/:namespaceId/permissions" element={<NamespacePermissions />} />
      <Route path="namespaces/:namespaceId/sources" element={<SourceList />} />
      <Route path="namespaces/:namespaceId/sources/connect" element={<ConnectSource />} />
      <Route path="namespaces/:namespaceId/sources/:sourceId" element={<SourceDetail />} />
      <Route path="namespaces/:namespaceId/sources/:dataSourceId/tables/:tableId" element={<TableDetail />} />
      <Route path="namespaces/:namespaceId/ontology" element={<OntologyPage />} />
      <Route path="namespaces/:namespaceId/ontology/proposals/:proposalId" element={<ProposalDetail />} />
      <Route path="namespaces/:namespaceId/ontology/graph" element={<GraphSearch />} />
      <Route path="namespaces/:namespaceId/ontology/induced" element={<InducedOntologyDetail />} />
      <Route path="namespaces/:namespaceId/ontology/induced/class" element={<OntologyClassDetail />} />
      <Route path="namespaces/:namespaceId/metrics" element={<MetricList />} />
      <Route path="namespaces/:namespaceId/metrics/create" element={<MetricForm />} />
      <Route path="namespaces/:namespaceId/metrics/:metricName" element={<MetricDetail />} />
      <Route path="namespaces/:namespaceId/metrics/:metricName/edit" element={<MetricForm />} />
      <Route path="system-health" element={<SystemHealthPage />} />
      <Route path="playground" element={<Playground />} />
      <Route path="playground/trace/:sessionId/:requestId" element={<TraceDetail />} />
      <Route path="mcp" element={<McpPage />} />
      <Route path="query-history" element={<QueryHistory />} />
      <Route path="query-history/:namespaceId/:requestId" element={<QueryTraceDetail />} />
    </Route>
  );
}
