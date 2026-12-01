/** Read-only publication checks returned by the workbench projection. */
export interface PublicationQuality {
  manuscript?: { version?: string | number | null; title?: string };
  delivery?: { level?: string; accepted?: boolean; blocking?: unknown[] };
  review?: {
    score?: number | null; threshold?: number; current?: boolean | null;
    semantic_reviewed?: boolean; decision?: string; reviewed_version?: string | number | null;
    coverage?: { completed?: number; total?: number; status?: string; followup_plan_pending?: boolean };
  };
  question_coverage?: {
    mapped?: number; answered?: number; total?: number; status?: string;
    items?: Array<{ question_id?: string; question?: string; status?: string;
      detail?: string; section_ids?: string[] }>;
  };
}
