@file:OptIn(ExperimentalLayoutApi::class)

package com.trainingplatform.trainingsync

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextDecoration
import androidx.compose.ui.unit.dp
import java.time.LocalDate
import java.time.LocalTime
import java.time.format.DateTimeFormatter
import java.util.Locale

/*
 * The Food tab: one day's log (today and the 7 days before it), like the Day view on the PC.
 * Every change is saved on the phone at once and synced to the PC when it can be reached.
 */

private val TIME_RE = Regex("([01]\\d|2[0-3]):[0-5]\\d")

/** A typed time as "HH:MM", or null. Takes 07:30, 7:30, 0730 or 730 (the number pad has no colon). */
private fun normalizeTime(input: String): String? {
    val s = input.trim()
    val digits = if (s.contains(':')) s.split(':').let { if (it.size == 2 && it[1].length == 2) it[0] + it[1] else null }
                 else s
    if (digits == null || digits.length !in 3..4 || !digits.all { it.isDigit() }) return null
    val padded = digits.padStart(4, '0')
    return "${padded.take(2)}:${padded.drop(2)}".takeIf { TIME_RE.matches(it) }
}

private fun fmtTime(t: String): String {
    val (h, m) = t.split(":").map { it.toInt() }
    return "${if (h % 12 == 0) 12 else h % 12}:%02d ${if (h < 12) "AM" else "PM"}".format(m)
}

private fun macros(n: Nutrition) = "P ${n.proteinG.fmt()} · C ${n.carbsG.fmt()} · F ${n.fatG.fmt()} g"

private fun nowTime(): String = LocalTime.now().format(DateTimeFormatter.ofPattern("HH:mm"))

private fun defaultTime(slot: String, day: String): String =
    SLOT_TIMES[slot] ?: if (day == LocalDate.now().toString()) nowTime() else "12:00"

private fun slotLabel(slot: String) = SLOTS.first { it.first == slot }.second

@Composable
private fun Muted(text: String, style: androidx.compose.ui.text.TextStyle = MaterialTheme.typography.bodySmall,
                  modifier: Modifier = Modifier) =
    Text(text, style = style, color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = modifier)

@Composable
fun FoodScreen(state: FoodState, onChanged: () -> Unit, onSyncNow: () -> Unit, modifier: Modifier = Modifier) {
    val today = LocalDate.now()
    var dayStr by rememberSaveable { mutableStateOf(today.toString()) }
    val first = today.minusDays(WINDOW_DAYS)
    val day = LocalDate.parse(dayStr).let { if (it < first || it > today) today else it }
    val iso = day.toString()
    val data = state.day(iso)
    val planned = state.planned(iso)
    val canAdd = state.library.foods.isNotEmpty() || state.library.meals.isNotEmpty()

    var addTo by remember { mutableStateOf<String?>(null) }
    var editing by remember { mutableStateOf<Entry?>(null) }
    val change: (() -> Unit) -> Unit = { action -> action(); onChanged() }

    LazyColumn(modifier.fillMaxSize().padding(horizontal = 16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        item {
            Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                OutlinedButton(onClick = { dayStr = day.minusDays(1).toString() }, enabled = day > first) { Text("‹") }
                Column(Modifier.weight(1f), horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(when (day) {
                        today -> "Today"
                        today.minusDays(1) -> "Yesterday"
                        else -> day.format(DateTimeFormatter.ofPattern("EEEE", Locale.US))
                    }, style = MaterialTheme.typography.headlineSmall)
                    Muted(day.format(DateTimeFormatter.ofPattern("EEE, MMM d", Locale.US)))
                }
                OutlinedButton(onClick = { dayStr = day.plusDays(1).toString() }, enabled = day < today) { Text("›") }
            }
        }
        item { TotalsCard(data, planned, state.targetFor(iso), onToggleComplete = { change { FoodRepo.setComplete(iso, !data.complete) } }) }
        if (!canAdd) item { Muted("Your foods haven't reached the phone yet. Sync with the PC while on home Wi-Fi.", MaterialTheme.typography.bodyMedium) }
        SLOTS.forEach { (slot, label) ->
            item(key = slot) {
                SlotCard(label, data.entries.filter { it.slot == slot }, planned.filter { it.first.slot == slot }, canAdd,
                    onAdd = { addTo = slot }, onEdit = { editing = it },
                    onAte = { item -> change { FoodRepo.ateIt(iso, item) } },
                    onSkip = { item, skip -> change { FoodRepo.setSkipped(iso, item, skip) } })
            }
        }
        item { WaterCard(data.water, onAdd = { oz -> change { FoodRepo.addWater(iso, oz) } }, onRemove = { w -> change { FoodRepo.removeWater(w) } }) }
        item { SyncLine(state, onSyncNow) }
        item { Spacer(Modifier.padding(bottom = 8.dp)) }
    }

    addTo?.let { slot ->
        AddEntryDialog(state.library, iso, slot, onDismiss = { addTo = null },
            onSave = { e -> addTo = null; change { FoodRepo.saveEntry(e) } })
    }
    editing?.let { entry ->
        EditEntryDialog(entry, onDismiss = { editing = null },
            onSave = { e -> editing = null; change { FoodRepo.saveEntry(e) } },
            onDelete = { editing = null; change { FoodRepo.deleteEntry(entry) } })
    }
}

@Composable
private fun TotalsCard(data: DayData, planned: List<Pair<PlanItem, Boolean>>, target: Target?, onToggleComplete: () -> Unit) {
    val total = data.entries.fold(Nutrition.ZERO) { t, e -> t + e.nutrition }
    val water = data.water.sumOf { it.flOz }
    val toEat = planned.filter { (p, skipped) -> p.available && !skipped }
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            Row(verticalAlignment = Alignment.Bottom) {
                Text("${total.kcal.fmt(0)}", style = MaterialTheme.typography.displaySmall, fontWeight = FontWeight.Bold)
                Muted(" kcal", MaterialTheme.typography.titleMedium)
                Spacer(Modifier.weight(1f))
                Text("${water.fmt()} oz water", style = MaterialTheme.typography.titleMedium)
            }
            Text(macros(total), style = MaterialTheme.typography.bodyLarge)
            if (target != null) {
                val left = target.kcal - total.kcal
                Text("of ${target.kcal.fmt(0)} kcal · " + if (left >= 0) "${left.fmt(0)} left" else "${(-left).fmt(0)} over",
                    fontWeight = FontWeight.SemiBold,
                    color = if (left < 0) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurface)
                LinearProgressIndicator(progress = { (total.kcal / target.kcal).toFloat().coerceIn(0f, 1f) },
                    modifier = Modifier.fillMaxWidth(),
                    color = if (left < 0) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.primary)
            } else {
                Muted("No daily target yet. Set one on the PC (Week plan tab).")
            }
            data.burn?.let { b ->
                // Balance only for a complete day whose WHOOP day has ended, like the PC.
                val balance = if (data.complete && !b.partial) (total.kcal - b.kcal).let { " · balance ${if (it > 0) "+" else ""}${it.fmt(0)} kcal" } else ""
                Muted("WHOOP burn ${b.kcal.fmt(0)} kcal${if (b.partial) " so far" else ""}$balance")
            }
            if (toEat.isNotEmpty()) {
                val projected = toEat.fold(total) { t, (p, _) -> t + p.nutrition }
                Muted("With the rest of your plan: ${projected.kcal.fmt(0)} kcal · ${macros(projected)}")
            }
            HorizontalDivider(Modifier.padding(vertical = 4.dp))
            Row(verticalAlignment = Alignment.CenterVertically) {
                if (data.complete) Text("✓ Complete", color = MaterialTheme.colorScheme.primary, fontWeight = FontWeight.SemiBold,
                    modifier = Modifier.weight(1f))
                else Muted("Not complete yet: doesn't count in trends.", MaterialTheme.typography.bodyMedium, Modifier.weight(1f))
                if (data.complete) OutlinedButton(onClick = onToggleComplete) { Text("Reopen") }
                else Button(onClick = onToggleComplete, enabled = data.entries.isNotEmpty()) { Text("Mark complete") }
            }
        }
    }
}

@Composable
private fun SlotCard(
    label: String, entries: List<Entry>, planned: List<Pair<PlanItem, Boolean>>, canAdd: Boolean,
    onAdd: () -> Unit, onEdit: (Entry) -> Unit, onAte: (PlanItem) -> Unit, onSkip: (PlanItem, Boolean) -> Unit,
) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 8.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(label, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                if (entries.isNotEmpty()) Muted(" · ${entries.sumOf { it.kcal }.fmt(0)} kcal", MaterialTheme.typography.titleSmall)
                Spacer(Modifier.weight(1f))
                TextButton(onClick = onAdd, enabled = canAdd) { Text("Add") }
            }
            if (entries.isEmpty() && planned.isEmpty()) Muted("Nothing logged.", MaterialTheme.typography.bodyMedium)
            entries.forEach { e ->
                HorizontalDivider()
                Row(Modifier.fillMaxWidth().clickable { onEdit(e) }.padding(vertical = 10.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text(e.name, fontWeight = FontWeight.SemiBold)
                        Muted(listOfNotNull(fmtTime(e.time), e.amount, e.brand).joinToString(" · "))
                    }
                    Column(horizontalAlignment = Alignment.End) {
                        Text("${e.kcal.fmt(0)} kcal", fontWeight = FontWeight.Bold)
                        Muted(macros(e.nutrition))
                    }
                }
            }
            planned.forEach { (p, skipped) ->
                HorizontalDivider()
                Column(Modifier.fillMaxWidth().padding(vertical = 10.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Column(Modifier.weight(1f)) {
                            Text(p.name, color = MaterialTheme.colorScheme.onSurfaceVariant, fontWeight = FontWeight.SemiBold,
                                textDecoration = if (skipped) TextDecoration.LineThrough else null)
                            val detail = if (p.available) listOfNotNull(fmtTime(p.time), p.amount, p.brand).joinToString(" · ")
                                else p.problem ?: "Not available"
                            Muted("${if (skipped) "Skipped" else "Planned"} · $detail")
                        }
                        Muted("${p.kcal.fmt(0)} kcal", MaterialTheme.typography.bodyMedium)
                    }
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        if (skipped) OutlinedButton(onClick = { onSkip(p, false) }) { Text("Undo skip") }
                        else {
                            if (p.available) Button(onClick = { onAte(p) }) { Text("Ate it") }
                            OutlinedButton(onClick = { onSkip(p, true) }) { Text("Skip") }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun WaterCard(water: List<Water>, onAdd: (Double) -> Unit, onRemove: (Water) -> Unit) {
    var other by rememberSaveable { mutableStateOf("") }
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(verticalAlignment = Alignment.Bottom) {
                Text("Water ", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
                Text(water.sumOf { it.flOz }.fmt(), style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
                Muted(" oz", MaterialTheme.typography.titleSmall)
            }
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                listOf(8.0, 16.0, 24.0).forEach { oz -> OutlinedButton(onClick = { onAdd(oz) }) { Text("+${oz.fmt()}") } }
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(other, { other = it }, label = { Text("Other (oz)") }, singleLine = true,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal), modifier = Modifier.weight(1f))
                val oz = other.toDoubleOrNull()
                Button(onClick = { onAdd(oz!!); other = "" }, enabled = oz != null && oz > 0 && oz <= 500) { Text("Add") }
            }
            if (water.isNotEmpty()) {
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    water.forEach { w -> AssistChip(onClick = { onRemove(w) }, label = { Text("${w.flOz.fmt()} oz  ×") }) }
                }
                Muted("Tap an amount to remove it.")
            }
        }
    }
}

@Composable
private fun SyncLine(state: FoodState, onSyncNow: () -> Unit) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            val last = state.lastSyncAt?.let {
                java.time.Instant.ofEpochMilli(it).atZone(java.time.ZoneId.systemDefault())
                    .format(DateTimeFormatter.ofPattern("EEE h:mm a", Locale.US))
            }
            Muted(when {
                state.syncing -> "Syncing with the PC…"
                state.outbox.size > 0 -> "${state.outbox.size} change(s) waiting to sync" + (last?.let { ". Last synced $it." } ?: ".")
                last != null -> "All synced. Last synced $last."
                else -> "Not synced yet."
            })
            state.syncMessage?.takeIf { it.startsWith("Not synced") || it.contains("refused") }?.let { Muted(it) }
        }
        TextButton(onClick = onSyncNow, enabled = !state.syncing) { Text("Sync now") }
    }
}

// ---------- dialogs ----------

private data class Source(val id: String, val isMeal: Boolean, val name: String, val detail: String, val food: Food?, val meal: Meal?)

private fun sourcesOf(lib: Library): List<Source> =
    lib.meals.map { m ->
        Source(m.id, true, m.name, if (m.portions == 1.0) "Saved meal" else "Saved meal · makes ${m.portions.fmt(2)} portions", null, m)
    } + lib.foods.map { f -> Source(f.id, false, f.name, listOfNotNull(f.brand, f.servingName).joinToString(" · "), f, null) }

/** Units something can be measured in, with the nutrition of one of each. */
private fun unitsOf(src: Source): List<Triple<String, String, Nutrition>> = when {
    src.meal != null -> listOf(Triple("portion", "portions", src.meal.perPortion))
    else -> {
        val f = src.food!!
        listOf(Triple("serving", "× ${f.servingName}", f.perServing)) +
            (f.servingGrams?.let { g -> listOf(Triple("g", "grams", f.perServing * (1.0 / g))) } ?: emptyList())
    }
}

@Composable
private fun SlotAndTime(slot: String, time: String, onSlot: (String) -> Unit, onTime: (String) -> Unit) {
    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        SLOTS.forEach { (key, label) -> FilterChip(selected = slot == key, onClick = { onSlot(key) }, label = { Text(label) }) }
    }
    val parsed = normalizeTime(time)
    OutlinedTextField(time, onTime, label = { Text("About when (24-hour, e.g. 0730 or 1845)") }, singleLine = true,
        isError = parsed == null, keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
        supportingText = { Text(parsed?.let { fmtTime(it) } ?: "Use 24-hour time, like 0730 for 7:30 AM") },
        modifier = Modifier.fillMaxWidth())
}

@Composable
private fun AddEntryDialog(lib: Library, day: String, initialSlot: String, onDismiss: () -> Unit, onSave: (Entry) -> Unit) {
    var search by remember { mutableStateOf("") }
    var pick by remember { mutableStateOf<Source?>(null) }
    var qty by remember { mutableStateOf("1") }
    var unit by remember { mutableStateOf("serving") }
    var slot by remember { mutableStateOf(initialSlot) }
    var time by remember { mutableStateOf(defaultTime(initialSlot, day)) }
    var timeTouched by remember { mutableStateOf(false) }

    val q = qty.toDoubleOrNull()
    val per = pick?.let { p -> unitsOf(p).firstOrNull { it.first == unit } }?.third
    val valid = pick != null && per != null && q != null && q > 0 && q <= 10_000 && normalizeTime(time) != null

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Add to ${slotLabel(initialSlot).lowercase()}") },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                OutlinedTextField(search, { search = it }, label = { Text("Search your foods and meals") }, singleLine = true,
                    modifier = Modifier.fillMaxWidth())
                val matches = sourcesOf(lib).filter { s ->
                    s == pick || search.isBlank() || "${s.name} ${s.detail}".contains(search.trim(), ignoreCase = true)
                }
                Column(Modifier.heightIn(max = 220.dp).verticalScroll(rememberScrollState())) {
                    if (matches.isEmpty()) Muted("Nothing matches. Add it on the PC first.", MaterialTheme.typography.bodyMedium)
                    matches.forEach { s ->
                        val selected = s == pick
                        Column(Modifier.fillMaxWidth().clickable {
                            pick = s; unit = unitsOf(s).first().first; qty = "1"
                        }.padding(vertical = 8.dp)) {
                            Text(s.name, fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
                                color = if (selected) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface)
                            Muted(s.detail)
                        }
                    }
                }
                pick?.let { p ->
                    val units = unitsOf(p)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                        OutlinedTextField(qty, { qty = it }, label = { Text("Amount") }, singleLine = true, isError = !(q != null && q > 0),
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal), modifier = Modifier.weight(1f))
                    }
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        units.forEach { (key, label, _) ->
                            FilterChip(selected = unit == key, onClick = {
                                val grams = p.food?.servingGrams
                                if (key != unit && q != null && grams != null) qty = (if (key == "g") q * grams else q / grams).fmt(2)
                                unit = key
                            }, label = { Text(label) })
                        }
                    }
                }
                SlotAndTime(slot, time, onSlot = { slot = it; if (!timeTouched) time = defaultTime(it, day) },
                    onTime = { time = it; timeTouched = true })
                if (valid) {
                    val n = per!! * q!!
                    Text("${pick!!.name}: ${n.kcal.fmt(0)} kcal · ${macros(n)}", fontWeight = FontWeight.SemiBold)
                }
            }
        },
        confirmButton = {
            Button(enabled = valid, onClick = {
                val p = pick!!
                val n = per!! * q!!
                val t = System.currentTimeMillis()
                onSave(Entry(
                    id = newId(), day = day, slot = slot, time = normalizeTime(time)!!,
                    foodId = p.food?.id, mealId = p.meal?.id, planItemId = null,
                    name = p.name, brand = p.food?.brand,
                    servingName = p.food?.servingName ?: "portion", servingGrams = p.food?.servingGrams,
                    quantity = q, unit = unit, kcal = n.kcal, proteinG = n.proteinG, carbsG = n.carbsG, fatG = n.fatG,
                    createdAt = t, updatedAt = t,
                ))
            }) { Text("Save") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}

@Composable
private fun EditEntryDialog(entry: Entry, onDismiss: () -> Unit, onSave: (Entry) -> Unit, onDelete: () -> Unit) {
    var qty by remember { mutableStateOf(entry.quantity.fmt(2)) }
    var unit by remember { mutableStateOf(entry.unit) }
    var slot by remember { mutableStateOf(entry.slot) }
    var time by remember { mutableStateOf(entry.time) }
    var armed by remember { mutableStateOf(false) }

    val q = qty.toDoubleOrNull()
    val valid = q != null && q > 0 && q <= 10_000 && normalizeTime(time) != null
    // Same food or meal, new amount: scale the entry's own saved values (what the PC does too).
    val scaled = if (valid) entry.nutrition * (entry.servings(q!!, unit) / entry.servings(entry.quantity, entry.unit)) else null
    val units = when {
        entry.unit == "portion" -> listOf("portion" to "portions")
        entry.servingGrams != null -> listOf("serving" to "× ${entry.servingName}", "g" to "grams")
        else -> listOf("serving" to "× ${entry.servingName}")
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(entry.name) },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                OutlinedTextField(qty, { qty = it }, label = { Text("Amount") }, singleLine = true, isError = !(q != null && q > 0),
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal), modifier = Modifier.fillMaxWidth())
                if (units.size > 1) FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    units.forEach { (key, label) ->
                        FilterChip(selected = unit == key, onClick = {
                            val g = entry.servingGrams
                            if (key != unit && q != null && g != null) qty = (if (key == "g") q * g else q / g).fmt(2)
                            unit = key
                        }, label = { Text(label) })
                    }
                }
                SlotAndTime(slot, time, onSlot = { slot = it }, onTime = { time = it })
                scaled?.let { Text("${it.kcal.fmt(0)} kcal · ${macros(it)}", fontWeight = FontWeight.SemiBold) }
                Muted("To log a different food, delete this and add the other one.")
                TextButton(onClick = { if (armed) onDelete() else armed = true }) {
                    Text(if (armed) "Tap again to delete" else "Delete", color = MaterialTheme.colorScheme.error)
                }
            }
        },
        confirmButton = {
            Button(enabled = valid, onClick = {
                val n = scaled!!
                onSave(entry.copy(slot = slot, time = normalizeTime(time)!!, quantity = q!!, unit = unit, kcal = n.kcal, proteinG = n.proteinG,
                    carbsG = n.carbsG, fatG = n.fatG, updatedAt = System.currentTimeMillis()))
            }) { Text("Save") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}
