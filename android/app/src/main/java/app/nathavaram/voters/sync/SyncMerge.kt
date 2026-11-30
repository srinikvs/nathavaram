package app.nathavaram.voters.sync

import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.VoterEntity
import app.nathavaram.voters.domain.Timestamps

enum class PushKind {
    APPLIED,
    CONFLICT,
    /** Server conflict/forbidden while a newer local draft exists — draft kept, not overwritten. */
    CONFLICT_DRAFT_KEPT,
    FORBIDDEN,
    PENDING_APPROVAL,
    PENDING_EXISTS,
    SERVER_ERROR,
    VALIDATION_ERROR,
    UNKNOWN,
}

/** Outcome of settling a change-request decision (not a push result). */
enum class RequestDecisionKind {
    APPROVED,
    RESTORED,
    DRAFT_KEPT,
    HARD_DELETED,
}

/** What to write after one push result. Pure data, so the rules can be unit tested. */
data class PushDecision(
    val kind: PushKind,
    val store: List<VoterEntity> = emptyList(),
    val conflict: ConflictEntity? = null,
)

/** What to write after a reject/cancel/approve settlement (after CAS). */
data class RequestDecision(
    val kind: RequestDecisionKind,
    val store: List<VoterEntity> = emptyList(),
    val conflict: ConflictEntity? = null,
)

/** What to write for one pulled change. */
data class PullDecision(
    val entity: VoterEntity,
    val keptLocal: Boolean,
    /** Optional Review note (e.g. older dirty draft replaced by a newer server row). */
    val conflict: ConflictEntity? = null,
)

/** The conflict/merge rules from docs/SYNC.md, free of I/O. */
object SyncMerge {

    /** Server review note written when hard-delete cancels a pending request. Exact match only. */
    const val HARD_DELETE_CANCEL_NOTE = "Cancelled: voter permanently deleted"

    /** Stable review_code for hard-delete cancel (preferred over note text match). */
    const val REVIEW_CODE_HARD_DELETE_CANCEL = "hard_delete_cancel"

    /** Shown when an approve lands but a newer local draft was kept. */
    const val APPROVED_NEWER_EDIT_NOTE =
        "Approved, but your newer edit was kept — review and resubmit."

    /** Shown when a pending request id is missing from successive settle responses. */
    const val PENDING_STATUS_UNKNOWN_NOTE =
        "Pending request status unknown — check My requests on the web, then sync again."

    /**
     * Shown when a hard-delete tombstones a row that still had a dirty or pending local draft.
     * The draft is preserved only in the ConflictEntity (PII-minimized), not in the voters row.
     */
    const val HARD_DELETE_DISCARDED_EDIT_NOTE =
        "Voter permanently deleted; your unsynced edit was discarded"

    /** Shown when pull replaces an older dirty draft with a newer server revision (#75 M5). */
    const val PULL_DISCARDED_DIRTY_NOTE =
        "Server update replaced your older unsynced edit — review and re-enter if needed."

    const val KIND_HARD_DELETED = "hard_deleted"
    const val KIND_PULL_DISCARDED = "pull_discarded_draft"

    /** Consecutive complete settle responses without this request id before clearing. */
    const val PENDING_ABSENT_LIMIT = 3

    /** After this many consecutive server_error results, park the draft under Review. */
    const val SERVER_ERROR_LIMIT = 5

    const val SERVER_ERROR_PARKED_NOTE =
        "Server kept failing this change — parked for review. Sync again later or edit and save."

    /** Device-side reject/cancel copy — full reviewer notes stay on the server (#72). */
    const val REJECTED_BY_REVIEWER_NOTE = "Rejected by reviewer"
    const val CANCELLED_BY_REVIEWER_NOTE = "Cancelled"

    fun toPushChange(e: VoterEntity): PushChange = PushChange(
        voterId = e.voterId,
        updatedAt = e.updatedAt,
        createdAt = e.createdAt,
        deleted = false,
        baseRevision = e.revision.takeIf { it > 0 },
        booth = e.booth, boothSNo = e.boothSNo, ward = e.ward, wardSNo = e.wardSNo,
        firstName = e.firstName, lastName = e.lastName, relativeName = e.relativeName,
        houseNo = e.houseNo, age = e.age, street = e.street, mobile = e.mobile, caste = e.caste,
        village = e.village, panchayath = e.panchayath, mandal = e.mandal,
        currentCity = e.currentCity, isLocal = e.isLocal, party = e.party,
        constituency = e.constituency,
    )

    fun toDto(e: VoterEntity): VoterDto = VoterDto(
        voterId = e.voterId,
        booth = e.booth, boothSNo = e.boothSNo, ward = e.ward, wardSNo = e.wardSNo,
        firstName = e.firstName, lastName = e.lastName, relativeName = e.relativeName,
        houseNo = e.houseNo, age = e.age, street = e.street, mobile = e.mobile, caste = e.caste,
        village = e.village, panchayath = e.panchayath, mandal = e.mandal,
        currentCity = e.currentCity, isLocal = e.isLocal, party = e.party,
        constituency = e.constituency,
        createdAt = e.createdAt, updatedAt = e.updatedAt, revision = e.revision,
        deletedAt = e.deletedAt, sourceId = e.sourceId,
    )

    /** A clean local row from a server record. Soft/hard deletes become stripped tombstones. */
    fun fromDto(dto: VoterDto, localRevision: Long = 0): VoterEntity =
        if (dto.deletedAt != null || dto.hardDeletedAt != null) {
            tombstone(dto, localRevision)
        } else {
            VoterEntity(
                voterId = dto.voterId,
                booth = dto.booth, boothSNo = dto.boothSNo, ward = dto.ward, wardSNo = dto.wardSNo,
                firstName = dto.firstName, lastName = dto.lastName, relativeName = dto.relativeName,
                houseNo = dto.houseNo, age = dto.age, street = dto.street, mobile = dto.mobile,
                caste = dto.caste, village = dto.village, panchayath = dto.panchayath,
                mandal = dto.mandal, currentCity = dto.currentCity, isLocal = dto.isLocal,
                party = dto.party, constituency = dto.constituency, createdAt = dto.createdAt,
                updatedAt = dto.updatedAt, revision = dto.revision, deletedAt = null,
                sourceId = dto.sourceId, dirty = false, localRevision = localRevision,
                pendingChangeRequestId = null, pendingApprovalStatus = null,
                pendingServerJson = null, pendingSubmittedRevision = null,
                parked = false, serverErrorCount = 0,
            )
        }

    fun tombstone(dto: VoterDto, localRevision: Long = 0): VoterEntity = VoterEntity(
        voterId = dto.voterId,
        firstName = "",
        createdAt = dto.createdAt,
        updatedAt = dto.updatedAt,
        revision = dto.revision,
        deletedAt = dto.deletedAt ?: dto.hardDeletedAt,
        sourceId = dto.sourceId,
        dirty = false,
        localRevision = localRevision,
        pendingChangeRequestId = null,
        pendingApprovalStatus = null,
        pendingServerJson = null,
        pendingSubmittedRevision = null,
        parked = false,
        serverErrorCount = 0,
    )

    /**
     * Pull merge. Hard-deleted server rows always become local tombstones (strip PII even while
     * dirty/pending — callers must surface [hardDeleteDiscardConflict] under Review). Otherwise
     * parked and pending rows keep the local edit; dirty newer locals stay. Older dirty drafts
     * that lose to a newer server revision produce a names-only Review note (#75 M5).
     */
    fun applyPulled(local: VoterEntity?, dto: VoterDto, now: String? = null): PullDecision {
        if (dto.hardDeletedAt != null) {
            val rev = local?.localRevision ?: 0L
            return PullDecision(tombstone(dto, rev), keptLocal = false)
        }
        // Parked drafts survive newer server revisions until save/discard (#75 H2).
        if (local != null && local.parked) {
            return PullDecision(
                local.copy(revision = maxOf(local.revision, dto.revision)),
                keptLocal = true,
            )
        }
        if (local != null && local.dirty && Timestamps.isNewer(local.updatedAt, dto.updatedAt)) {
            return PullDecision(
                local.copy(revision = maxOf(local.revision, dto.revision)),
                keptLocal = true,
            )
        }
        if (local != null && local.pendingChangeRequestId != null) {
            // Soft-delete while pending: hide from search; keep minimized meta (no server PII).
            val deletedAt = dto.deletedAt ?: local.deletedAt
            val meta = encodePendingMeta(local, dto)
            return PullDecision(
                local.copy(
                    revision = maxOf(local.revision, dto.revision),
                    deletedAt = deletedAt,
                    pendingServerJson = meta,
                ),
                keptLocal = true,
            )
        }
        val entity = fromDto(dto, local?.localRevision ?: 0L)
        // Older/same-timestamp dirty draft replaced by server — names-only note (#75 M5).
        val conflict = if (local != null && local.dirty && now != null) {
            pullDiscardedConflict(local, now)
        } else {
            null
        }
        return PullDecision(entity, keptLocal = false, conflict = conflict)
    }

    fun applyPushResult(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
        now: String,
    ): PushDecision {
        return when (result.status) {
            ResultStatus.APPLIED -> applied(local, pushed, result)
            ResultStatus.CONFLICT -> serverWins(PushKind.CONFLICT, ResultStatus.CONFLICT, local, pushed, result, now)
            ResultStatus.FORBIDDEN -> serverWins(PushKind.FORBIDDEN, ResultStatus.FORBIDDEN, local, pushed, result, now)
            ResultStatus.PENDING_APPROVAL -> pendingApproval(local, pushed, result)
            ResultStatus.PENDING_EXISTS -> pendingExists(local, pushed, result, now)
            ResultStatus.SERVER_ERROR -> serverError(local, pushed, now)
            ResultStatus.VALIDATION_ERROR -> PushDecision(
                PushKind.VALIDATION_ERROR,
                conflict = minimizedConflict(
                    local ?: pushed, ResultStatus.VALIDATION_ERROR, result.message, now,
                ),
            )
            else -> PushDecision(PushKind.UNKNOWN)
        }
    }

    /**
     * Queue ack. Records [pendingSubmittedRevision] = the pushed draft's [localRevision].
     *
     * When a newer local edit exists (#75 C1): keep the newer draft dirty, but still record
     * [pendingChangeRequestId] + [pendingSubmittedRevision]=pushed.localRevision so a later
     * pending_exists cannot treat the newer draft as a lost-ack of the older submit.
     */
    private fun pendingApproval(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
    ): PushDecision {
        val current = local ?: pushed
        val newerLocal = local != null && local.localRevision != pushed.localRevision
        if (newerLocal) {
            val meta = encodePendingMeta(current, result.serverRecord)
            return PushDecision(
                PushKind.PENDING_APPROVAL,
                store = listOf(
                    current.copy(
                        dirty = true,
                        revision = maxOf(current.revision, result.serverRevision ?: current.revision),
                        pendingChangeRequestId = result.changeRequestId,
                        pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                        pendingSubmittedRevision = pushed.localRevision,
                        pendingServerJson = meta,
                        serverErrorCount = 0,
                        parked = false,
                    ),
                ),
            )
        }
        val meta = encodePendingMeta(current, result.serverRecord)
        val kept = current.copy(
            dirty = false,
            revision = maxOf(current.revision, result.serverRevision ?: current.revision),
            pendingChangeRequestId = result.changeRequestId,
            pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            pendingServerJson = meta,
            pendingSubmittedRevision = pushed.localRevision,
            localRevision = current.localRevision,
            serverErrorCount = 0,
            parked = false,
        )
        return PushDecision(PushKind.PENDING_APPROVAL, store = listOf(kept))
    }

    /**
     * One-pending-per-voter (or lost ack of our own submit).
     *
     * Lost-ack (#75 C1): only when a recorded [pendingSubmittedRevision] equals the pushed
     * draft's [localRevision] (and an owned [changeRequestId] is returned). A null recorded
     * submitted revision never counts — that stops a newer draft from being linked clean after
     * edit-during-push.
     */
    private fun pendingExists(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
        now: String,
    ): PushDecision {
        val current = local ?: pushed
        val ownRequestId = result.changeRequestId // server omits when not ours
        // Lost-ack only: recorded submitted revision matches the exact draft that was pushed.
        val lostAckOfOurs = ownRequestId != null &&
            current.localRevision == pushed.localRevision &&
            current.pendingSubmittedRevision == pushed.localRevision &&
            (current.pendingChangeRequestId == null ||
                current.pendingChangeRequestId == ownRequestId)
        if (lostAckOfOurs) {
            val meta = encodePendingMeta(current, result.serverRecord)
            return PushDecision(
                PushKind.PENDING_EXISTS,
                store = listOf(
                    current.copy(
                        dirty = false,
                        revision = maxOf(current.revision, result.serverRevision ?: current.revision),
                        pendingChangeRequestId = ownRequestId,
                        pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                        pendingSubmittedRevision = pushed.localRevision,
                        pendingServerJson = meta,
                        serverErrorCount = 0,
                        parked = false,
                    ),
                ),
            )
        }
        // Edit-while-pending or foreign collision: keep the draft dirty; leave markers alone.
        val kept = current.copy(
            dirty = true,
            pendingChangeRequestId = current.pendingChangeRequestId,
            pendingApprovalStatus = current.pendingApprovalStatus,
            pendingSubmittedRevision = current.pendingSubmittedRevision,
            pendingServerJson = current.pendingServerJson,
        )
        return PushDecision(
            PushKind.PENDING_EXISTS,
            store = listOf(kept),
            conflict = minimizedConflict(
                current, ResultStatus.PENDING_EXISTS, result.message, now,
            ),
        )
    }

    /**
     * Build a [SyncCas.Proposal] for a terminal request status. Caller re-reads the live row and
     * runs [SyncCas.apply] inside a Room transaction.
     */
    fun proposeAfterRequestDecided(
        local: VoterEntity,
        status: String,
        reviewNote: String?,
        now: String,
        reviewCode: String? = null,
    ): SyncCas.Proposal {
        val expected = local.pendingSubmittedRevision ?: local.localRevision
        val note = rejectMessage(status, reviewNote, reviewCode)
        val clearedMarkers = local.copy(
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
            pendingSubmittedRevision = null,
            pendingAbsentCount = 0,
        )

        if (status == "approved") {
            val approveNote = minimizedConflict(
                local, status, APPROVED_NEWER_EDIT_NOTE, now,
            )
            // #70: clear markers only; pull delivers the approved row.
            val matched = clearedMarkers.copy(dirty = false, parked = false)
            return SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = matched,
                conflictMismatched = approveNote,
                kindMatched = RequestDecisionKind.APPROVED,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            )
        }

        if (isHardDeleteCancel(status, reviewNote, reviewCode)) {
            val marker = tombstone(
                VoterDto(
                    voterId = local.voterId,
                    firstName = "",
                    createdAt = local.createdAt,
                    updatedAt = now,
                    revision = local.revision,
                    deletedAt = now,
                    hardDeletedAt = now,
                ),
                local.localRevision,
            )
            val hdNote = hardDeletedConflict(local, note, now)
            return SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = marker,
                conflictMatched = hdNote,
                conflictMismatched = hdNote,
                kindMatched = RequestDecisionKind.HARD_DELETED,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            )
        }

        // Reject/cancel: no local server snapshot. Never leave dirty=true (#73 H2) — creates would
        // re-push forever. Updates stay clean with operator values only until pull restores the
        // server row (server bumps revision on reject/cancel so pull delivers it — #73 H1).
        val isCreate = local.revision <= 0L
        val rejectConflict = minimizedConflict(local, status, note, now)
        return SyncCas.Proposal(
            expectedLocalRevision = expected,
            matched = clearedMarkers.copy(dirty = false, parked = false),
            conflictMatched = rejectConflict,
            conflictMismatched = rejectConflict,
            kindMatched = if (isCreate) RequestDecisionKind.DRAFT_KEPT else RequestDecisionKind.RESTORED,
            kindMismatched = RequestDecisionKind.DRAFT_KEPT,
        )
    }

    /** Convenience for unit tests: propose + CAS against the same snapshot. */
    fun afterRequestDecided(
        local: VoterEntity,
        status: String,
        reviewNote: String?,
        now: String,
        reviewCode: String? = null,
    ): RequestDecision = SyncCas.apply(
        local,
        proposeAfterRequestDecided(local, status, reviewNote, now, reviewCode),
    )

    /**
     * Hard-delete cancel: prefer [reviewCode] == [REVIEW_CODE_HARD_DELETE_CANCEL]; fall back to
     * exact [HARD_DELETE_CANCEL_NOTE] match for older servers.
     */
    fun isHardDeleteCancel(
        status: String,
        reviewNote: String?,
        reviewCode: String? = null,
    ): Boolean {
        if (status != "cancelled") return false
        if (reviewCode == REVIEW_CODE_HARD_DELETE_CANCEL) return true
        return reviewNote?.trim().orEmpty() == HARD_DELETE_CANCEL_NOTE
    }

    /**
     * Minimized pending meta: voter id, revisions, changed field names, and (when [server] is
     * known) operator values for those fields only. With no server baseline (#73 C1) store
     * **names only** — never values — so a dirty-draft / hard-delete Review note cannot dump
     * the full local row into `conflicts.local_json`.
     */
    fun encodePendingMeta(local: VoterEntity, server: VoterDto?): String {
        val changed = mutableListOf<String>()
        val values = linkedMapOf<String, String?>()
        for (spec in VoterFields.ALL) {
            val lv = spec.fromEntity(local)
            if (server == null) {
                // Names only: fields that look set on the draft (no values).
                if (!lv.isNullOrEmpty() && spec.wire != "is_local") {
                    changed += spec.wire
                }
                continue
            }
            val sv = spec.fromDto(server)
            if (lv != sv) {
                changed += spec.wire
                values[spec.wire] = lv
            }
        }
        return SyncJson.json.encodeToString(
            PendingMeta.serializer(),
            PendingMeta(
                voterId = local.voterId,
                baseRevision = local.revision.takeIf { it > 0 },
                localRevision = local.localRevision,
                changedFields = changed,
                localValues = values,
            ),
        )
    }

    /** Names-only projection for hard-delete discards — never operator field values (#73 C1). */
    fun encodeNamesOnlyMeta(local: VoterEntity): String {
        val fromPending = decodePendingMeta(local.pendingServerJson)
        val fields = fromPending?.changedFields?.takeIf { it.isNotEmpty() }
            ?: run {
                val named = mutableListOf<String>()
                for (spec in VoterFields.ALL) {
                    val lv = spec.fromEntity(local)
                    if (!lv.isNullOrEmpty() && spec.wire != "is_local") named += spec.wire
                }
                named
            }
        return SyncJson.json.encodeToString(
            PendingMeta.serializer(),
            PendingMeta(
                voterId = local.voterId,
                baseRevision = local.revision.takeIf { it > 0 },
                localRevision = local.localRevision,
                changedFields = fields,
                localValues = emptyMap(),
            ),
        )
    }

    fun decodePendingMeta(raw: String?): PendingMeta? =
        raw?.let {
            runCatching { SyncJson.json.decodeFromString(PendingMeta.serializer(), it) }.getOrNull()
        }

    fun hasUnsyncedDraft(local: VoterEntity): Boolean =
        local.dirty || local.parked || local.pendingChangeRequestId != null

    fun minimizedConflictJson(local: VoterEntity, server: VoterDto? = null): String {
        if (server != null) {
            return encodePendingMeta(local, server)
        }
        decodePendingMeta(local.pendingServerJson)?.let {
            return SyncJson.json.encodeToString(PendingMeta.serializer(), it)
        }
        return encodePendingMeta(local, server = null)
    }

    fun hardDeleteDiscardConflict(local: VoterEntity, now: String): ConflictEntity? {
        if (!hasUnsyncedDraft(local)) return null
        return hardDeletedConflict(local, HARD_DELETE_DISCARDED_EDIT_NOTE, now)
    }

    fun pullDiscardedConflict(local: VoterEntity, now: String): ConflictEntity =
        ConflictEntity(
            voterId = local.voterId,
            kind = KIND_PULL_DISCARDED,
            message = PULL_DISCARDED_DIRTY_NOTE,
            detectedAt = now,
            localJson = encodeNamesOnlyMeta(local),
            serverJson = null,
        )

    fun hardDeletedConflict(local: VoterEntity, message: String?, now: String): ConflictEntity =
        ConflictEntity(
            voterId = local.voterId,
            kind = KIND_HARD_DELETED,
            message = message,
            detectedAt = now,
            localJson = encodeNamesOnlyMeta(local),
            serverJson = null,
        )

    fun minimizedConflict(
        local: VoterEntity,
        kind: String,
        message: String?,
        now: String,
        server: VoterDto? = null,
    ): ConflictEntity {
        if (kind == KIND_HARD_DELETED) {
            return hardDeletedConflict(local, message, now)
        }
        return ConflictEntity(
            voterId = local.voterId,
            kind = kind,
            message = message,
            detectedAt = now,
            localJson = minimizedConflictJson(local, server),
            serverJson = null,
        )
    }

    private fun rejectMessage(
        status: String,
        reviewNote: String?,
        reviewCode: String? = null,
    ): String {
        // Do not store free-text reviewer notes on device (#72); full note stays on the server.
        val trimmed = reviewNote?.trim().orEmpty()
        val hasReason = trimmed.isNotEmpty()
        return when (status) {
            "rejected" -> if (hasReason) {
                "$REJECTED_BY_REVIEWER_NOTE (note:${trimmed.length})"
            } else {
                "Rejected"
            }
            "cancelled" -> if (isHardDeleteCancel(status, reviewNote, reviewCode)) {
                HARD_DELETE_CANCEL_NOTE
            } else if (hasReason) {
                "$CANCELLED_BY_REVIEWER_NOTE (note:${trimmed.length})"
            } else {
                CANCELLED_BY_REVIEWER_NOTE
            }
            else -> status
        }
    }

    private fun serverError(local: VoterEntity?, pushed: VoterEntity, now: String): PushDecision {
        val current = (local ?: pushed).copy(dirty = true)
        val next = current.serverErrorCount + 1
        if (next >= SERVER_ERROR_LIMIT) {
            // Park: dirty=false so dirtyRows skips it; parked=true so pull keeps values (#75 H2).
            return PushDecision(
                PushKind.SERVER_ERROR,
                store = listOf(
                    current.copy(dirty = false, serverErrorCount = 0, parked = true),
                ),
                conflict = minimizedConflict(
                    current, ResultStatus.SERVER_ERROR, SERVER_ERROR_PARKED_NOTE, now,
                ),
            )
        }
        return PushDecision(
            PushKind.SERVER_ERROR,
            store = listOf(current.copy(serverErrorCount = next)),
        )
    }

    private fun serverWins(
        kind: PushKind,
        status: String,
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
        now: String,
    ): PushDecision {
        val record = result.serverRecord
        // Hard-delete on the server: always scrub PII locally; never keep a dirty draft in voters.
        if (record?.hardDeletedAt != null) {
            val draft = local ?: pushed
            val marker = tombstone(record, draft.localRevision)
            val discard = hardDeleteDiscardConflict(draft.copy(dirty = true), now)
                ?: minimizedConflict(draft, KIND_HARD_DELETED, HARD_DELETE_DISCARDED_EDIT_NOTE, now)
            return PushDecision(kind, store = listOf(marker), conflict = discard)
        }
        if (local != null && local.localRevision != pushed.localRevision) {
            // Bump revision to max so later pulls do not treat this draft as stale (#75 M3).
            val bumped = maxOf(local.revision, record?.revision ?: local.revision)
            return PushDecision(
                PushKind.CONFLICT_DRAFT_KEPT,
                store = listOf(local.copy(dirty = true, revision = bumped)),
                conflict = minimizedConflict(
                    local, "conflict_draft_kept", result.message, now, server = record,
                ),
            )
        }
        val note = minimizedConflict(
            local ?: pushed, status, result.message, now, server = record,
        )
        return if (record == null) {
            PushDecision(kind, conflict = note)
        } else {
            PushDecision(
                kind,
                store = listOf(
                    fromDto(record, local?.localRevision ?: pushed.localRevision)
                        .copy(serverErrorCount = 0),
                ),
                conflict = note,
            )
        }
    }

    private fun applied(local: VoterEntity?, pushed: VoterEntity, result: PushResult): PushDecision {
        val record = result.serverRecord
        if (local == null) {
            return PushDecision(PushKind.APPLIED, store = listOfNotNull(record?.let { fromDto(it) }))
        }
        val seen = record?.revision ?: result.serverRevision ?: local.revision
        if (local.localRevision != pushed.localRevision) {
            return PushDecision(
                PushKind.APPLIED,
                store = listOf(
                    local.copy(
                        revision = maxOf(local.revision, seen),
                        dirty = true,
                        serverErrorCount = 0,
                    ),
                ),
            )
        }
        val clean = record?.let { fromDto(it, local.localRevision) } ?: local.copy(
            revision = seen,
            dirty = false,
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
            pendingSubmittedRevision = null,
        )
        return PushDecision(
            PushKind.APPLIED,
            store = listOf(clean.copy(serverErrorCount = 0)),
        )
    }
}
