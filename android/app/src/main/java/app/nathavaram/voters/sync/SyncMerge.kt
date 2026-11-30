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
data class PullDecision(val entity: VoterEntity, val keptLocal: Boolean)

/** The conflict/merge rules from docs/SYNC.md, free of I/O. */
object SyncMerge {

    /** Server review note written when hard-delete cancels a pending request. Exact match only. */
    const val HARD_DELETE_CANCEL_NOTE = "Cancelled: voter permanently deleted"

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

    const val KIND_HARD_DELETED = "hard_deleted"

    /** Consecutive complete settle responses without this request id before clearing. */
    const val PENDING_ABSENT_LIMIT = 3

    private val DIGIT_RUN = Regex("""\d{4,}""")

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
    )

    /**
     * Pull merge. Hard-deleted server rows always become local tombstones (strip PII even while
     * dirty/pending — callers must surface [hardDeleteDiscardConflict] under Review). Otherwise
     * pending rows keep the local edit and refresh [pendingServerJson]; dirty newer locals stay.
     */
    fun applyPulled(local: VoterEntity?, dto: VoterDto): PullDecision {
        if (dto.hardDeletedAt != null) {
            val rev = local?.localRevision ?: 0L
            return PullDecision(tombstone(dto, rev), keptLocal = false)
        }
        if (local != null && local.dirty && Timestamps.isNewer(local.updatedAt, dto.updatedAt)) {
            return PullDecision(
                local.copy(revision = maxOf(local.revision, dto.revision)),
                keptLocal = true,
            )
        }
        if (local != null && local.pendingApprovalStatus != null) {
            val serverJson = encodeRestoreSnapshot(dto)
            // Soft-delete while pending: hide from search, keep draft + snapshot for restore.
            val deletedAt = dto.deletedAt ?: local.deletedAt
            return PullDecision(
                local.copy(
                    revision = maxOf(local.revision, dto.revision),
                    deletedAt = deletedAt,
                    pendingServerJson = serverJson,
                ),
                keptLocal = true,
            )
        }
        return PullDecision(fromDto(dto, local?.localRevision ?: 0L), keptLocal = false)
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
            ResultStatus.SERVER_ERROR -> PushDecision(
                PushKind.SERVER_ERROR,
                store = listOf((local ?: pushed).copy(dirty = true)),
            )
            ResultStatus.VALIDATION_ERROR -> PushDecision(
                PushKind.VALIDATION_ERROR,
                conflict = conflictNote(pushed.voterId, ResultStatus.VALIDATION_ERROR, result, local ?: pushed, null, now),
            )
            else -> PushDecision(PushKind.UNKNOWN)
        }
    }

    /**
     * Queue ack. Records [pendingSubmittedRevision] = the pushed draft's [localRevision].
     *
     * Ack-mismatch (#68): when a newer local edit exists (higher [localRevision] than the
     * pushed draft), never attach [changeRequestId] / pending status to that newer draft —
     * leave it dirty for a normal later push. Only the draft that was actually pushed gets
     * pending markers.
     */
    private fun pendingApproval(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
    ): PushDecision {
        val current = local ?: pushed
        val serverJson = result.serverRecord?.let { encodeRestoreSnapshot(it) }
        val newerLocal = local != null && local.localRevision != pushed.localRevision
        if (newerLocal) {
            // Do not stamp the newer draft with the older submit's request id.
            return PushDecision(
                PushKind.PENDING_APPROVAL,
                store = listOf(
                    current.copy(
                        dirty = true,
                        revision = maxOf(current.revision, result.serverRevision ?: current.revision),
                    ),
                ),
            )
        }
        val kept = current.copy(
            dirty = false,
            revision = maxOf(current.revision, result.serverRevision ?: current.revision),
            pendingChangeRequestId = result.changeRequestId,
            pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            pendingServerJson = serverJson ?: current.pendingServerJson,
            pendingSubmittedRevision = pushed.localRevision,
            localRevision = current.localRevision,
        )
        return PushDecision(PushKind.PENDING_APPROVAL, store = listOf(kept))
    }

    /**
     * One-pending-per-voter (or lost ack of our own submit).
     *
     * Never clear [dirty] or move [pendingSubmittedRevision] unless this is a true lost-ack of
     * the exact draft that was submitted (#69): no newer localRevision than an already-recorded
     * submitted revision, and the server returned our own [changeRequestId].
     */
    private fun pendingExists(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
        now: String,
    ): PushDecision {
        val current = local ?: pushed
        val ownRequestId = result.changeRequestId // server omits when not ours
        val newerThanSubmitted = current.pendingSubmittedRevision != null &&
            current.localRevision > current.pendingSubmittedRevision!!
        // Lost-ack only: same pushed snapshot, no newer offline edit, and an owned request id.
        val lostAckOfOurs = ownRequestId != null &&
            current.localRevision == pushed.localRevision &&
            !newerThanSubmitted &&
            (current.pendingSubmittedRevision == null ||
                current.pendingSubmittedRevision == pushed.localRevision) &&
            (current.pendingChangeRequestId == null ||
                current.pendingChangeRequestId == ownRequestId)
        if (lostAckOfOurs) {
            val serverJson = result.serverRecord?.let { encodeRestoreSnapshot(it) }
            return PushDecision(
                PushKind.PENDING_EXISTS,
                store = listOf(
                    current.copy(
                        dirty = false,
                        revision = maxOf(current.revision, result.serverRevision ?: current.revision),
                        pendingChangeRequestId = ownRequestId,
                        pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
                        pendingSubmittedRevision = pushed.localRevision,
                        pendingServerJson = serverJson ?: current.pendingServerJson,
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
            pendingServerJson = result.serverRecord?.let { encodeRestoreSnapshot(it) }
                ?: current.pendingServerJson,
        )
        return PushDecision(
            PushKind.PENDING_EXISTS,
            store = listOf(kept),
            conflict = conflictNote(
                pushed.voterId,
                ResultStatus.PENDING_EXISTS,
                result,
                current,
                result.serverRecord,
                now,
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
    ): SyncCas.Proposal {
        val expected = local.pendingSubmittedRevision ?: local.localRevision
        val note = rejectMessage(status, reviewNote)
        val clearedMarkers = local.copy(
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
            pendingSubmittedRevision = null,
            pendingAbsentCount = 0,
        )

        if (status == "approved") {
            val approveNote = ConflictEntity(
                voterId = local.voterId,
                kind = status,
                message = APPROVED_NEWER_EDIT_NOTE,
                detectedAt = now,
                localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                serverJson = local.pendingServerJson,
            )
            // #70: never write pendingServerJson as committed — it predates the approval.
            // Clear markers only; keep the submitted local field values until pull applies
            // the authoritative approved row (dirty=false so pull can overwrite).
            val matched = clearedMarkers.copy(
                dirty = false,
                pendingAbsentCount = 0,
            )
            // SyncCas also refuses approve when local.dirty (#68), even if revisions match.
            return SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = matched,
                conflictMismatched = approveNote,
                kindMatched = RequestDecisionKind.APPROVED,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            )
        }

        if (isHardDeleteCancel(status, reviewNote, local.pendingServerJson)) {
            val dto = decodeServer(local.pendingServerJson)
            val marker = tombstone(
                VoterDto(
                    voterId = local.voterId,
                    firstName = "",
                    createdAt = dto?.createdAt ?: local.createdAt,
                    updatedAt = dto?.updatedAt ?: now,
                    revision = dto?.revision ?: local.revision,
                    deletedAt = dto?.deletedAt ?: now,
                    hardDeletedAt = dto?.hardDeletedAt ?: now,
                    sourceId = dto?.sourceId,
                ),
                local.localRevision,
            )
            return SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = marker,
                conflictMatched = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = note,
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
                conflictMismatched = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = note,
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
                kindMatched = RequestDecisionKind.HARD_DELETED,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            )
        }

        val restored = decodeServer(local.pendingServerJson)?.let { fromDto(it, local.localRevision) }
        if (restored == null) {
            // No server copy: keep as unsynced draft with Rejected/Cancelled state.
            return SyncCas.Proposal(
                expectedLocalRevision = expected,
                matched = clearedMarkers.copy(dirty = true),
                conflictMatched = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = note,
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
                conflictMismatched = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = note,
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
                kindMatched = RequestDecisionKind.DRAFT_KEPT,
                kindMismatched = RequestDecisionKind.DRAFT_KEPT,
            )
        }
        return SyncCas.Proposal(
            expectedLocalRevision = expected,
            matched = restored.copy(
                dirty = false,
                pendingChangeRequestId = null,
                pendingApprovalStatus = null,
                pendingServerJson = null,
                pendingSubmittedRevision = null,
            ),
            conflictMatched = ConflictEntity(
                voterId = local.voterId,
                kind = status,
                message = note,
                detectedAt = now,
                localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                serverJson = local.pendingServerJson,
            ),
            conflictMismatched = ConflictEntity(
                voterId = local.voterId,
                kind = status,
                message = note,
                detectedAt = now,
                localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                serverJson = local.pendingServerJson,
            ),
            kindMatched = RequestDecisionKind.RESTORED,
            kindMismatched = RequestDecisionKind.DRAFT_KEPT,
        )
    }

    /** Convenience for unit tests: propose + CAS against the same snapshot. */
    fun afterRequestDecided(
        local: VoterEntity,
        status: String,
        reviewNote: String?,
        now: String,
    ): RequestDecision = SyncCas.apply(local, proposeAfterRequestDecided(local, status, reviewNote, now))

    fun isHardDeleteCancel(status: String, reviewNote: String?, pendingServerJson: String?): Boolean {
        if (status != "cancelled") return false
        val note = reviewNote?.trim().orEmpty()
        if (note == HARD_DELETE_CANCEL_NOTE) return true
        val dto = decodeServer(pendingServerJson) ?: return false
        return dto.hardDeletedAt != null
    }

    private fun decodeServer(raw: String?): VoterDto? =
        raw?.let {
            runCatching { SyncJson.json.decodeFromString(VoterDto.serializer(), it) }.getOrNull()
        }

    /**
     * Full personal-field snapshot of the current server row while a request is pending
     * (restore after Reject/Cancel). This is a plaintext duplicate of the server record —
     * Room is unencrypted at rest (`allowBackup=false` only); SQLCipher (or equivalent) is a
     * prerequisite before pending snapshots ship with real voter PII.
     */
    internal fun encodeRestoreSnapshot(dto: VoterDto): String =
        SyncJson.json.encodeToString(
            VoterDto.serializer(),
            VoterDto(
                voterId = dto.voterId,
                booth = dto.booth,
                boothSNo = dto.boothSNo,
                ward = dto.ward,
                wardSNo = dto.wardSNo,
                firstName = dto.firstName,
                lastName = dto.lastName,
                relativeName = dto.relativeName,
                houseNo = dto.houseNo,
                age = dto.age,
                street = dto.street,
                mobile = dto.mobile,
                caste = dto.caste,
                village = dto.village,
                panchayath = dto.panchayath,
                mandal = dto.mandal,
                currentCity = dto.currentCity,
                isLocal = dto.isLocal,
                party = dto.party,
                constituency = dto.constituency,
                createdAt = dto.createdAt,
                updatedAt = dto.updatedAt,
                revision = dto.revision,
                deletedAt = dto.deletedAt,
                hardDeletedAt = dto.hardDeletedAt,
                sourceId = dto.sourceId,
            ),
        )

    /** Strip digit runs so manager notes cannot leave mobiles in ConflictEntity.message. */
    internal fun sanitizeReviewNote(note: String, maxLen: Int = 200): String {
        val cleaned = DIGIT_RUN.replace(note.trim(), "****")
        return if (cleaned.length <= maxLen) cleaned else cleaned.take(maxLen)
    }

    /**
     * True when the local row still has an unsynced draft or a pending request that a hard-delete
     * would otherwise drop silently.
     */
    fun hasUnsyncedDraft(local: VoterEntity): Boolean =
        local.dirty || local.pendingChangeRequestId != null

    /**
     * PII-minimized draft for Review after a hard-delete: keep identity fields useful to the
     * operator, drop mobile/address/caste and other sensitive columns.
     */
    fun minimizedDraftJson(local: VoterEntity): String =
        SyncJson.json.encodeToString(
            VoterDto.serializer(),
            VoterDto(
                voterId = local.voterId,
                firstName = local.firstName,
                lastName = local.lastName,
                party = local.party,
                createdAt = local.createdAt,
                updatedAt = local.updatedAt,
                revision = local.revision,
            ),
        )

    /** Conflict note when a hard-delete discards a dirty or pending local draft. */
    fun hardDeleteDiscardConflict(local: VoterEntity, now: String): ConflictEntity? {
        if (!hasUnsyncedDraft(local)) return null
        return ConflictEntity(
            voterId = local.voterId,
            kind = KIND_HARD_DELETED,
            message = HARD_DELETE_DISCARDED_EDIT_NOTE,
            detectedAt = now,
            localJson = minimizedDraftJson(local),
            serverJson = null,
        )
    }

    private fun rejectMessage(status: String, reviewNote: String?): String {
        val reason = reviewNote?.let { sanitizeReviewNote(it) }.orEmpty()
        return when (status) {
            "rejected" -> if (reason.isNotEmpty()) "Rejected: $reason" else "Rejected"
            "cancelled" -> if (reason.isNotEmpty()) "Cancelled: $reason" else "Cancelled"
            else -> status
        }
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
                ?: ConflictEntity(
                    voterId = draft.voterId,
                    kind = KIND_HARD_DELETED,
                    message = HARD_DELETE_DISCARDED_EDIT_NOTE,
                    detectedAt = now,
                    localJson = minimizedDraftJson(draft),
                    serverJson = null,
                )
            return PushDecision(kind, store = listOf(marker), conflict = discard)
        }
        if (local != null && local.localRevision != pushed.localRevision) {
            return PushDecision(
                PushKind.CONFLICT_DRAFT_KEPT,
                store = listOf(local.copy(dirty = true)),
                conflict = conflictNote(
                    pushed.voterId,
                    "conflict_draft_kept",
                    result,
                    local,
                    result.serverRecord,
                    now,
                ),
            )
        }
        val note = conflictNote(pushed.voterId, status, result, local ?: pushed, record, now)
        return if (record == null) {
            PushDecision(kind, conflict = note)
        } else {
            PushDecision(
                kind,
                store = listOf(fromDto(record, local?.localRevision ?: pushed.localRevision)),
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
                store = listOf(local.copy(revision = maxOf(local.revision, seen), dirty = true)),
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
        return PushDecision(PushKind.APPLIED, store = listOf(clean))
    }

    private fun conflictNote(
        voterId: String,
        kind: String,
        result: PushResult,
        localSnapshot: VoterEntity,
        server: VoterDto?,
        now: String,
    ): ConflictEntity = ConflictEntity(
        voterId = voterId,
        kind = kind,
        message = result.message,
        detectedAt = now,
        localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(localSnapshot)),
        serverJson = server?.let { SyncJson.json.encodeToString(VoterDto.serializer(), it) },
    )
}
