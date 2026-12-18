// Mount point for the evidence drawer (10C): a ranked window's contextual deep review, opened on request.

import { useState } from "react";
import type { CandidateView, EventRef } from "../../api/analysis";
import { DeepReview } from "./DeepReview";

export function DeepReviewToggle({ jobId, cv, cited }: { jobId: string; cv: CandidateView; cited: EventRef[] }) {
  const [open, setOpen] = useState(false);
  const c = cv.candidate;
  return (
    <div className="deep-review-mount">
      <button type="button" className="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? "Close deep review" : "Deep review"}
      </button>
      {open && (
        <DeepReview jobId={jobId} subject={c.subject_ref} period={c.period} candidate={cv}
                    cited={cited.length ? cited : cv.review.draft?.event_refs ?? []} />
      )}
    </div>
  );
}
