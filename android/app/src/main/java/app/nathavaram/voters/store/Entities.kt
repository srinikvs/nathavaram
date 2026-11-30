package app.nathavaram.voters.store

import androidx.room.ColumnInfo
import androidx.room.Entity
import androidx.room.Index
import androidx.room.PrimaryKey

/**
 * One voter row: every docs/SCHEMA.md column, plus the local-only [dirty] flag. [voterId] (the
 * EPIC number) is the primary key, exactly as on the server: there is no separate row id.
 */
@Entity(
    tableName = "voters",
    indices = [Index("dirty"), Index("deleted_at")],
)
data class VoterEntity(
    @PrimaryKey @ColumnInfo(name = "voter_id") val voterId: String,
    val booth: String? = null,
    @ColumnInfo(name = "booth_s_no") val boothSNo: String? = null,
    val ward: String? = null,
    @ColumnInfo(name = "ward_s_no") val wardSNo: String? = null,
    @ColumnInfo(name = "first_name") val firstName: String,
    @ColumnInfo(name = "last_name") val lastName: String? = null,
    @ColumnInfo(name = "relative_name") val relativeName: String? = null,
    @ColumnInfo(name = "house_no") val houseNo: String? = null,
    val age: Int? = null,
    val street: String? = null,
    val mobile: String? = null,
    val caste: String? = null,
    val village: String? = null,
    val panchayath: String? = null,
    val mandal: String? = null,
    @ColumnInfo(name = "current_city") val currentCity: String? = null,
    /** Local / Non-Local. Defaults to Non-Local (false). */
    @ColumnInfo(name = "is_local", defaultValue = "0") val isLocal: Boolean = false,
    val party: String? = null,
    val constituency: String? = null,
    @ColumnInfo(name = "created_at") val createdAt: String,
    @ColumnInfo(name = "updated_at") val updatedAt: String,
    val revision: Long = 0,
    @ColumnInfo(name = "deleted_at") val deletedAt: String? = null,
    @ColumnInfo(name = "source_id") val sourceId: String? = null,
    /** True while the row has local edits the server has not accepted yet. */
    val dirty: Boolean = false,
    /**
     * Monotonic local edit sequence. Bumped on every local save. Server-driven writes
     * compare-and-set against this (or [pendingSubmittedRevision]) so a newer offline edit
     * is never overwritten by an approve/reject/pull that raced the save.
     */
    @ColumnInfo(name = "local_revision", defaultValue = "0") val localRevision: Long = 0,
    /**
     * When set, a User role push was queued for Manager / Super Admin review.
     * The local edit is kept; [dirty] is false so we do not re-push until the request settles
     * (unless the operator edits again).
     */
    @ColumnInfo(name = "pending_change_request_id") val pendingChangeRequestId: Long? = null,
    @ColumnInfo(name = "pending_approval_status") val pendingApprovalStatus: String? = null,
    /**
     * Minimized pending meta JSON ([app.nathavaram.voters.sync.PendingMeta]): voter id,
     * revisions, changed field names, and operator values for those fields only — never a
     * full server row. After Reject/Cancel, authoritative server values come from pull.
     */
    @ColumnInfo(name = "pending_server_json") val pendingServerJson: String? = null,
    /**
     * [localRevision] of the draft that was actually submitted for [pendingChangeRequestId].
     * Approve/reject CAS against this so a newer local edit (higher [localRevision]) is kept.
     */
    @ColumnInfo(name = "pending_submitted_revision") val pendingSubmittedRevision: Long? = null,
    /**
     * Consecutive successful settle responses that omitted [pendingChangeRequestId].
     * After [app.nathavaram.voters.sync.SyncMerge.PENDING_ABSENT_LIMIT], markers clear with a note.
     */
    @ColumnInfo(name = "pending_absent_count", defaultValue = "0") val pendingAbsentCount: Int = 0,
    /**
     * Consecutive `server_error` push results for this row. After
     * [app.nathavaram.voters.sync.SyncMerge.SERVER_ERROR_LIMIT] the draft is parked under Review.
     */
    @ColumnInfo(name = "server_error_count", defaultValue = "0") val serverErrorCount: Int = 0,
    /**
     * True after [serverErrorCount] hits the park limit. Parked rows keep local values across
     * pulls (even when [dirty] is false) until the operator saves or discards the Review note.
     */
    @ColumnInfo(name = "parked", defaultValue = "0") val parked: Boolean = false,
)

/** Lightweight projection for compare-and-set captures before a pull. */
data class LocalRevisionRow(
    @ColumnInfo(name = "voter_id") val voterId: String,
    @ColumnInfo(name = "local_revision") val localRevision: Long,
)

/** A push the server did not apply, kept until the operator has looked at it. One per voter. */
@Entity(tableName = "conflicts")
data class ConflictEntity(
    @PrimaryKey @ColumnInfo(name = "voter_id") val voterId: String,
    val kind: String,
    val message: String?,
    @ColumnInfo(name = "detected_at") val detectedAt: String,
    /** Minimized [app.nathavaram.voters.sync.PendingMeta] JSON — never a full voter row. */
    @ColumnInfo(name = "local_json") val localJson: String?,
    /** Always null (#72 data minimization); kept for Room schema stability. */
    @ColumnInfo(name = "server_json") val serverJson: String? = null,
)

/** The single sync cursor row (`id = 1`). */
@Entity(tableName = "sync_state")
data class SyncStateEntity(
    @PrimaryKey val id: Int = 1,
    @ColumnInfo(name = "server_revision") val serverRevision: Long = 0,
)
