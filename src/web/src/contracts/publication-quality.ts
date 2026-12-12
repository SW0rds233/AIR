/** Read-only publication checks returned by the workbench projection. */
export interface PublicationQuality {
  manuscript?: { version?: string | number | null; title?: string; document_kind?: 'paper' | 'research_memo' | null };
  writing?: { state?: 'not_started' | 'incomplete' | 'completed'; completed?: number | null;
    total?: number | null; metadata_completed?: boolean; checkpoint_available?: boolean };
  delivery?: { level?: string; accepted?: boolean; blocking?: unknown[] };
  review?: {
    state?: 'not_started' | 'incomplete' | 'completed';
    score?: number | null; threshold?: number; current?: boolean | null;
    semantic_reviewed?: boolean; decision?: string; reviewed_version?: string | number | null;
    provisional_scores?: { completed?: number; total?: number; category_scores?: Record<string, number> };
    partial_findings?: Array<{ issue_id?: string; severity?: string; summary: string; quoted_text?: string }>;
    coverage?: { completed?: number; total?: number; status?: string; followup_plan_pending?: boolean;
      errors?: string[]; by_kind?: Record<string, { completed: number; total: number }> };
  };
  question_coverage?: {
    mapped?: number; answered?: number; total?: number; status?: string;
    items?: Array<{ question_id?: string; question?: string; status?: string;
      detail?: string; section_ids?: string[] }>;
  };
}
