package app.nathavaram.voters.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import app.nathavaram.voters.R
import app.nathavaram.voters.store.ConflictEntity
import app.nathavaram.voters.store.Migrations
import app.nathavaram.voters.sync.ConflictDiff
import app.nathavaram.voters.sync.ResultStatus

@Composable
fun ConflictsScreen(vm: AppViewModel) {
    val conflicts by vm.conflicts.collectAsState()

    Column(modifier = Modifier.fillMaxSize().padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Text("Needs review", style = MaterialTheme.typography.headlineSmall)
        TextButton(onClick = { vm.go(Screen.Search) }) { Text("Back") }
        if (conflicts.isEmpty()) Text("Nothing to review.")
        LazyColumn(verticalArrangement = Arrangement.spacedBy(12.dp)) {
            items(conflicts, key = { it.voterId }) { conflict ->
                ConflictCard(conflict, onDismiss = { vm.dismissConflict(conflict.voterId) })
                HorizontalDivider()
            }
        }
    }
}

@Composable
private fun ConflictCard(conflict: ConflictEntity, onDismiss: () -> Unit) {
    val meta = ConflictDiff.decodeMeta(conflict.localJson)

    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(headline(conflict.kind), style = MaterialTheme.typography.titleMedium)
        conflict.message?.let { msg -> ConflictMessage(msg) }
        if (meta != null && meta.changedFields.isNotEmpty()) {
            Text("Your changed fields: ${meta.changedFields.joinToString(", ")}")
            // Values only when present (pending meta with a server baseline). Hard-delete /
            // no-baseline notes are names-only (#73 C1).
            meta.changedFields.forEach { field ->
                if (meta.localValues.containsKey(field)) {
                    Text("$field: “${meta.localValues[field] ?: "-"}”")
                }
            }
        }
        TextButton(onClick = onDismiss) { Text("Dismiss") }
    }
}

@Composable
private fun ConflictMessage(message: String) {
    val notice = Migrations.PRIVACY_UPGRADE_NOTE
    val privacy = stringResource(R.string.conflict_privacy_upgrade)
    when {
        message == notice -> Text(privacy)
        message.endsWith(notice) -> {
            val prefix = message
                .removeSuffix(notice)
                .trimEnd(' ', '—', '-')
                .trimEnd()
            if (prefix.isNotEmpty()) Text(prefix)
            Text(privacy)
        }
        else -> Text(message)
    }
}

private fun headline(kind: String): String = when (kind) {
    ResultStatus.CONFLICT -> "Changed on the server — the server version was kept"
    ResultStatus.FORBIDDEN -> "Your role cannot change this — the server version was kept"
    ResultStatus.VALIDATION_ERROR -> "The server rejected this edit — fix it and save again"
    ResultStatus.PENDING_EXISTS -> "A request is already pending — your draft was kept"
    ResultStatus.SERVER_ERROR -> "Temporary server error — will retry"
    "conflict_draft_kept" -> "Changed on the server — your newer draft was kept"
    "hard_deleted" -> "Voter was permanently deleted by a manager"
    "rejected" -> "Rejected — edit and save to resubmit"
    "cancelled" -> "Cancelled — edit and save to resubmit"
    "pending_status_unknown" -> "Pending request status unknown"
    else -> "Sync note"
}
