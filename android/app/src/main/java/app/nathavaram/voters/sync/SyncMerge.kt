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

/** What to write after one push result. Pure data, so the rules can be unit tested. */
data class PushDecision(
    val kind: PushKind,
    val store: List<VoterEntity> = emptyList(),
    val conflict: ConflictEntity? = null,
)

/** What to write for one pulled change. */
data class PullDecision(val entity: VoterEntity, val keptLocal: Boolean)

/** The conflict/merge rules from docs/SYNC.md, free of I/O. */
object SyncMerge {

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

    /** A clean local row from a server record. A deleted record becomes a stripped tombstone. */
    fun fromDto(dto: VoterDto): VoterEntity =
        if (dto.deletedAt != null) tombstone(dto) else VoterEntity(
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
        deletedAt = dto.deletedAt,
        sourceId = dto.sourceId,
        dirty = false,
        pendingChangeRequestId = null,
        pendingApprovalStatus = null,
        pendingServerJson = null,
    )

    /**
     * Dirty newer locals stay. Rows waiting on Pending Approval keep their local edit until the
     * change request reaches a terminal status (handled in SyncEngine), even if another edit
     * bumps the server revision.
     */
    fun applyPulled(local: VoterEntity?, dto: VoterDto): PullDecision {
        if (local != null && local.dirty && Timestamps.isNewer(local.updatedAt, dto.updatedAt)) {
            return PullDecision(local.copy(revision = maxOf(local.revision, dto.revision)), keptLocal = true)
        }
        if (local != null && local.pendingApprovalStatus != null) {
            // Keep pending markers and the local edit; only bump revision when useful for base_revision.
            return PullDecision(
                local.copy(revision = maxOf(local.revision, dto.revision)),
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
     * After Reject/Cancel with no newer local draft: restore the server snapshot and clear pending.
     * If [dirty] is already true (a second offline edit), only clear pending markers.
     */
    fun afterRequestDecided(
        local: VoterEntity,
        status: String,
        reviewNote: String?,
        now: String,
    ): PushDecision {
        val cleared = local.copy(
            pendingChangeRequestId = null,
            pendingApprovalStatus = null,
            pendingServerJson = null,
        )
        if (status == "approved") {
            return PushDecision(PushKind.APPLIED, store = listOf(cleared))
        }
        if (local.dirty) {
            // Preserve the second offline draft; do not restore over it.
            return PushDecision(
                PushKind.PENDING_EXISTS,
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
        val restored = local.pendingServerJson?.let { raw ->
            runCatching {
                fromDto(SyncJson.json.decodeFromString(VoterDto.serializer(), raw))
            }.getOrNull()
        } ?: cleared.copy(dirty = false)
        return PushDecision(
            PushKind.FORBIDDEN,
            store = listOf(restored.copy(dirty = false, pendingChangeRequestId = null, pendingApprovalStatus = null, pendingServerJson = null)),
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
