package app.nathavaram.voters.sync

import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.VoterEntity

/**
 * Single gate for every server-driven write to a local voter row.
 *
 * Compare-and-set on [VoterEntity.localRevision] (or the revision captured before a network
 * call / [VoterEntity.pendingSubmittedRevision]): only replace field values when the live row
 * still matches [expectedLocalRevision]. Otherwise keep the newer local edit dirty and only
 * clear/update pending markers.
 *
 * Approve + [VoterEntity.dirty] always takes the mismatch branch (#68): never apply a server
 * snapshot over an unsynced local draft.
 */
object SyncCas {

    data class Proposal(
        /** [VoterEntity.localRevision] that must still match the live row. */
        val expectedLocalRevision: Long,
        /** Full row to store when CAS succeeds. */
        val matched: VoterEntity,
        /**
         * When CAS fails: keep [current] field values, apply these pending-marker clears,
         * force dirty=true. Ignored fields on this entity are taken from the live row.
         */
        val clearPendingOnMismatch: Boolean = true,
        val conflictMatched: ConflictEntity? = null,
        val conflictMismatched: ConflictEntity? = null,
        val kindMatched: RequestDecisionKind = RequestDecisionKind.RESTORED,
        val kindMismatched: RequestDecisionKind = RequestDecisionKind.DRAFT_KEPT,
    )

    fun apply(current: VoterEntity, proposal: Proposal): RequestDecision {
        // Hard-delete always scrubs PII from the voters row (#71). A dirty/pending draft is
        // preserved only as a Review ConflictEntity, never left in Room as an active edit.
        if (proposal.kindMatched == RequestDecisionKind.HARD_DELETED) {
            val hadDraft = SyncMerge.hasUnsyncedDraft(current) ||
                current.localRevision != proposal.expectedLocalRevision
            val conflict = when {
                SyncMerge.hasUnsyncedDraft(current) ->
                    SyncMerge.hardDeleteDiscardConflict(current, proposal.conflictMatched?.detectedAt
                        ?: proposal.conflictMismatched?.detectedAt
                        ?: current.updatedAt)
                hadDraft -> proposal.conflictMismatched
                else -> proposal.conflictMatched
            }
            return RequestDecision(
                RequestDecisionKind.HARD_DELETED,
                store = listOf(proposal.matched.copy(localRevision = current.localRevision)),
                conflict = conflict,
            )
        }
        val approveOverDirty =
            proposal.kindMatched == RequestDecisionKind.APPROVED && current.dirty
        val matched = !approveOverDirty && current.localRevision == proposal.expectedLocalRevision
        return if (matched) {
            RequestDecision(
                proposal.kindMatched,
                store = listOf(
                    proposal.matched.copy(
                        localRevision = current.localRevision,
                    ),
                ),
                conflict = proposal.conflictMatched,
            )
        } else {
            val kept = if (proposal.clearPendingOnMismatch) {
                current.copy(
                    dirty = true,
                    pendingChangeRequestId = null,
                    pendingApprovalStatus = null,
                    pendingServerJson = null,
                    pendingSubmittedRevision = null,
                    pendingAbsentCount = 0,
                )
            } else {
                current.copy(dirty = true)
            }
            RequestDecision(
                proposal.kindMismatched,
                store = listOf(kept),
                conflict = proposal.conflictMismatched,
            )
        }
    }
}
