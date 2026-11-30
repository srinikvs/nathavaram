package app.nathavaram.voters.sync

import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.VoterEntity
import app.nathavaram.voters.domain.Timestamps

enum class PushKind {
    APPLIED,
    CONFLICT,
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

/** What to write after a reject/cancel/approve settlement. */
data class RequestDecision(
    val kind: RequestDecisionKind,
    val store: List<VoterEntity> = emptyList(),
    val conflict: ConflictEntity? = null,
)

/** What to write for one pulled change. */
data class PullDecision(val entity: VoterEntity, val keptLocal: Boolean)

/** The conflict/merge rules from docs/SYNC.md, free of I/O. */
object SyncMerge {

    /** Server review note written when hard-delete cancels a pending request. */
    const val HARD_DELETE_CANCEL_NOTE = "Cancelled: voter permanently deleted"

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
    fun fromDto(dto: VoterDto): VoterEntity =
        if (dto.deletedAt != null || dto.hardDeletedAt != null) tombstone(dto) else VoterEntity(
            voterId = dto.voterId,
            booth = dto.booth, boothSNo = dto.boothSNo, ward = dto.ward, wardSNo = dto.wardSNo,
            firstName = dto.firstName, lastName = dto.lastName, relativeName = dto.relativeName,
            houseNo = dto.houseNo, age = dto.age, street = dto.street, mobile = dto.mobile,
            caste = dto.caste, village = dto.village, panchayath = dto.panchayath,
            mandal = dto.mandal, currentCity = dto.currentCity, isLocal = dto.isLocal,
            party = dto.party, constituency = dto.constituency, createdAt = dto.createdAt, updatedAt = dto.updatedAt,
            revision = dto.revision, deletedAt = null, sourceId = dto.sourceId, dirty = false,
            pendingChangeRequestId = null, pendingApprovalStatus = null, pendingServerJson = null,
        )

    fun tombstone(dto: VoterDto): VoterEntity = VoterEntity(
        voterId = dto.voterId,
        firstName = "",
        createdAt = dto.createdAt,
        updatedAt = dto.updatedAt,
        revision = dto.revision,
        deletedAt = dto.deletedAt ?: dto.hardDeletedAt,
        sourceId = dto.sourceId,
        dirty = false,
        pendingChangeRequestId = null,
        pendingApprovalStatus = null,
        pendingServerJson = null,
    )

    /**
     * Dirty newer locals stay. Rows waiting on Pending Approval keep their local edit until the
     * change request reaches a terminal status, but refresh [pendingServerJson] with the latest
     * pulled server row so Reject restores current state (not the submit-time snapshot).
     */
    fun applyPulled(local: VoterEntity?, dto: VoterDto): PullDecision {
        if (local != null && local.dirty && Timestamps.isNewer(local.updatedAt, dto.updatedAt)) {
            return PullDecision(local.copy(revision = maxOf(local.revision, dto.revision)), keptLocal = true)
        }
        if (local != null && local.pendingApprovalStatus != null) {
            val serverJson = SyncJson.json.encodeToString(VoterDto.serializer(), dto)
            return PullDecision(
                local.copy(
                    revision = maxOf(local.revision, dto.revision),
                    pendingServerJson = serverJson,
                ),
                keptLocal = true,
            )
        }
        return PullDecision(fromDto(dto), keptLocal = false)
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
     * Keep the local edit, clear dirty, store request id + a copy of the unchanged server row
     * so Reject/Cancel can restore without silently re-pushing.
     */
    private fun pendingApproval(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
    ): PushDecision {
        val current = local ?: pushed
        // Only ack this draft when the local row still matches what we pushed.
        if (local != null && local.updatedAt != pushed.updatedAt) {
            return PushDecision(
                PushKind.PENDING_EXISTS,
                store = listOf(
                    local.copy(
                        dirty = true,
                        revision = maxOf(local.revision, result.serverRevision ?: local.revision),
                        pendingChangeRequestId = result.changeRequestId ?: local.pendingChangeRequestId,
                        pendingApprovalStatus = local.pendingApprovalStatus ?: ResultStatus.PENDING_APPROVAL,
                        pendingServerJson = result.serverRecord?.let {
                            SyncJson.json.encodeToString(VoterDto.serializer(), it)
                        } ?: local.pendingServerJson,
                    ),
                ),
            )
        }
        val serverJson = result.serverRecord?.let {
            SyncJson.json.encodeToString(VoterDto.serializer(), it)
        }
        val kept = current.copy(
            dirty = false,
            revision = maxOf(current.revision, result.serverRevision ?: current.revision),
            pendingChangeRequestId = result.changeRequestId,
            pendingApprovalStatus = ResultStatus.PENDING_APPROVAL,
            pendingServerJson = serverJson ?: current.pendingServerJson,
        )
        return PushDecision(PushKind.PENDING_APPROVAL, store = listOf(kept))
    }

    /** One-pending-per-voter conflict: keep the newer local draft dirty for later resubmit. */
    private fun pendingExists(
        local: VoterEntity?,
        pushed: VoterEntity,
        result: PushResult,
        now: String,
    ): PushDecision {
        val current = local ?: pushed
        val kept = current.copy(
            dirty = true,
            revision = maxOf(current.revision, result.serverRevision ?: current.revision),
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
     * After Reject/Cancel with no newer local draft: restore the latest server snapshot
     * (kept fresh on each pull). Hard-delete cancels become a tombstone — never resurrect PII.
     * If [dirty] is already true (a second offline edit), only clear pending markers.
     */
    fun afterRequestDecided(
        local: VoterEntity,
        status: String,
        reviewNote: String?,
        now: String,
    ): RequestDecision {
        val cleared = local.copy(
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
        )
        if (status == "approved") {
            // Adopt the server's current record (refreshed on each pull while pending).
            val fromServer = decodeServer(local.pendingServerJson)?.let(::fromDto)
            val stored = (fromServer ?: cleared).copy(
                dirty = false,
                pendingChangeRequestId = null,
                pendingApprovalStatus = null,
                pendingServerJson = null,
            )
            return RequestDecision(RequestDecisionKind.APPROVED, store = listOf(stored))
        }
        if (local.dirty) {
            // Preserve the second offline draft; do not restore over it.
            return RequestDecision(
                RequestDecisionKind.DRAFT_KEPT,
                store = listOf(cleared.copy(dirty = true)),
                conflict = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = rejectMessage(status, reviewNote),
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = local.pendingServerJson,
                ),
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
            )
            return RequestDecision(
                RequestDecisionKind.HARD_DELETED,
                store = listOf(marker),
                conflict = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = rejectMessage(status, reviewNote),
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
            )
        }
        val restored = decodeServer(local.pendingServerJson)?.let(::fromDto)
        if (restored == null) {
            // No saved server copy (legacy pending): keep as an unsynced draft with Rejected state.
            return RequestDecision(
                RequestDecisionKind.DRAFT_KEPT,
                store = listOf(cleared.copy(dirty = true)),
                conflict = ConflictEntity(
                    voterId = local.voterId,
                    kind = status,
                    message = rejectMessage(status, reviewNote),
                    detectedAt = now,
                    localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                    serverJson = null,
                ),
            )
        }
        return RequestDecision(
            RequestDecisionKind.RESTORED,
            store = listOf(
                restored.copy(
                    dirty = false,
                    pendingChangeRequestId = null,
                    pendingApprovalStatus = null,
                    pendingServerJson = null,
                ),
            ),
            conflict = ConflictEntity(
                voterId = local.voterId,
                kind = status,
                message = rejectMessage(status, reviewNote),
                detectedAt = now,
                localJson = SyncJson.json.encodeToString(VoterDto.serializer(), toDto(local)),
                serverJson = local.pendingServerJson,
            ),
        )
    }

    fun isHardDeleteCancel(status: String, reviewNote: String?, pendingServerJson: String?): Boolean {
        if (status != "cancelled") return false
        val note = reviewNote?.trim().orEmpty()
        if (note == HARD_DELETE_CANCEL_NOTE || note.contains("permanently deleted", ignoreCase = true)) {
            return true
        }
        val dto = decodeServer(pendingServerJson) ?: return false
        return dto.hardDeletedAt != null
    }

    private fun decodeServer(raw: String?): VoterDto? =
        raw?.let {
            runCatching { SyncJson.json.decodeFromString(VoterDto.serializer(), it) }.getOrNull()
        }

    private fun rejectMessage(status: String, reviewNote: String?): String {
        val reason = reviewNote?.trim().orEmpty()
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
        // Only clear/overwrite when the ack matches the draft we pushed (updatedAt = local change id).
        if (local != null && local.dirty && local.updatedAt != pushed.updatedAt) {
            return PushDecision(
                PushKind.PENDING_EXISTS,
                store = listOf(
                    local.copy(
                        dirty = true,
                        revision = maxOf(local.revision, result.serverRevision ?: local.revision),
                    ),
                ),
                conflict = conflictNote(pushed.voterId, status, result, local, result.serverRecord, now),
            )
        }
        val record = result.serverRecord
        val note = conflictNote(pushed.voterId, status, result, local ?: pushed, record, now)
        return if (record == null) PushDecision(kind, conflict = note)
        else PushDecision(kind, store = listOf(fromDto(record)), conflict = note)
    }

    private fun applied(local: VoterEntity?, pushed: VoterEntity, result: PushResult): PushDecision {
        val record = result.serverRecord
        if (local == null) {
            return PushDecision(PushKind.APPLIED, store = listOfNotNull(record?.let(::fromDto)))
        }
        val seen = record?.revision ?: result.serverRevision ?: local.revision
        if (local.updatedAt != pushed.updatedAt) {
            return PushDecision(
                PushKind.APPLIED,
                store = listOf(local.copy(revision = maxOf(local.revision, seen), dirty = true)),
            )
        }
        val clean = record?.let(::fromDto) ?: local.copy(
            revision = seen,
            dirty = false,
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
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
