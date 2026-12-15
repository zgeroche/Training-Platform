package com.trainingplatform.trainingsync

import android.content.Context
import android.util.Log
import com.google.gson.FieldNamingPolicy
import com.google.gson.Gson
import com.google.gson.GsonBuilder
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.io.File
import java.time.LocalDate
import java.util.UUID

/*
 * Food logging on the phone. The phone keeps its own copy of the food library, the week plan and
 * the last 8 days (food.json in the app's private storage), so logging works with no connection.
 * Every change goes into an outbox and is applied to the copy straight away. A sync (POST
 * /api/phone/food/sync, see app/phone_food.py) sends the outbox; the server keeps the newer
 * version of each record and answers with a complete fresh copy, which replaces ours.
 *
 * Field names are camelCase here and snake_case on the wire (Gson converts: proteinG <-> protein_g).
 * Times are epoch milliseconds.
 */

const val WINDOW_DAYS = 7L  // the phone keeps today and this many days before it

val SLOTS = listOf("breakfast" to "Breakfast", "lunch" to "Lunch", "dinner" to "Dinner", "snack" to "Snacks")
val SLOT_TIMES = mapOf("breakfast" to "07:30", "lunch" to "12:00", "dinner" to "18:30")

data class Nutrition(val kcal: Double, val proteinG: Double, val carbsG: Double, val fatG: Double) {
    operator fun plus(o: Nutrition) = Nutrition(kcal + o.kcal, proteinG + o.proteinG, carbsG + o.carbsG, fatG + o.fatG)
    operator fun times(f: Double) = Nutrition(kcal * f, proteinG * f, carbsG * f, fatG * f)

    companion object {
        val ZERO = Nutrition(0.0, 0.0, 0.0, 0.0)
    }
}

data class Food(
    val id: String, val name: String, val brand: String?, val servingName: String, val servingGrams: Double?,
    val kcal: Double, val proteinG: Double, val carbsG: Double, val fatG: Double,
) {
    val perServing get() = Nutrition(kcal, proteinG, carbsG, fatG)
}

data class MealFood(val foodName: String)
data class Meal(val id: String, val name: String, val portions: Double, val perPortion: Nutrition, val items: List<MealFood>?)
data class Library(val foods: List<Food>, val meals: List<Meal>)

data class PlanItem(
    val id: String, val weekday: Int, val slot: String, val time: String,
    val foodId: String?, val mealId: String?, val quantity: Double, val unit: String,
    val available: Boolean, val problem: String?, val name: String, val brand: String?, val amount: String,
    val kcal: Double, val proteinG: Double, val carbsG: Double, val fatG: Double,
) {
    val nutrition get() = Nutrition(kcal, proteinG, carbsG, fatG)
}

data class Plan(val id: String, val startsOn: String, val name: String?, val items: List<PlanItem>)

data class Entry(
    val id: String, val day: String, val slot: String, val time: String,
    val foodId: String?, val mealId: String?, val planItemId: String?,
    val name: String, val brand: String?, val servingName: String, val servingGrams: Double?,
    val quantity: Double, val unit: String,
    val kcal: Double, val proteinG: Double, val carbsG: Double, val fatG: Double,
    val createdAt: Long, val updatedAt: Long, val deletedAt: Long? = null,
) {
    val nutrition get() = Nutrition(kcal, proteinG, carbsG, fatG)

    /** How many servings (or portions) an amount is, by this entry's own serving weight. */
    fun servings(q: Double, u: String): Double = if (u == "g") q / (servingGrams ?: 1.0) else q

    val amount: String
        get() = when (unit) {
            "g" -> "${quantity.fmt()} g"
            "portion" -> "${quantity.fmt()} portion${if (quantity == 1.0) "" else "s"}"
            else -> if (quantity == 1.0) servingName else "${quantity.fmt()} × $servingName"
        }
}

/** A daily calorie target, used from startsOn until the next one starts. */
data class Target(val startsOn: String, val kcal: Double)

/** WHOOP's burn for a day; partial while that WHOOP day is still going. */
data class Burn(val kcal: Double, val partial: Boolean)

data class Water(val id: String, val day: String, val flOz: Double, val createdAt: Long, val updatedAt: Long, val deletedAt: Long? = null)
data class Skip(val planItemId: String, val skipped: Boolean, val updatedAt: Long)
data class DayData(
    val day: String, val complete: Boolean, val completeUpdatedAt: Long?,
    val entries: List<Entry>, val water: List<Water>, val skips: List<Skip>, val burn: Burn? = null,
) {
    companion object {
        fun empty(day: String) = DayData(day, false, null, emptyList(), emptyList(), emptyList(), null)
    }
}

data class DayChange(val day: String, val complete: Boolean, val updatedAt: Long)
data class SkipChange(val day: String, val planItemId: String, val skipped: Boolean, val updatedAt: Long)

/** Changes made on the phone and not yet confirmed by the PC. Keyed so a later change replaces an earlier one. */
data class Outbox(
    val entries: Map<String, Entry> = emptyMap(),
    val water: Map<String, Water> = emptyMap(),
    val days: Map<String, DayChange> = emptyMap(),
    val skips: Map<String, SkipChange> = emptyMap(),
) {
    val size get() = entries.size + water.size + days.size + skips.size

    /** What's left once the server has the `sent` versions (anything changed again since stays). */
    fun minus(sent: Outbox) = Outbox(
        entries.filter { (k, v) -> sent.entries[k] != v },
        water.filter { (k, v) -> sent.water[k] != v },
        days.filter { (k, v) -> sent.days[k] != v },
        skips.filter { (k, v) -> sent.skips[k] != v },
    )
}

data class FoodState(
    val library: Library = Library(emptyList(), emptyList()),
    val plans: List<Plan> = emptyList(),
    val targets: List<Target> = emptyList(),
    val days: Map<String, DayData> = emptyMap(),
    val outbox: Outbox = Outbox(),
    val lastSyncAt: Long? = null,
    val syncMessage: String? = null,
    val syncing: Boolean = false,
) {
    fun day(d: String) = days[d] ?: DayData.empty(d)

    /** The calorie target in use on a day: the latest one starting on or before it. */
    fun targetFor(d: String): Target? = targets.filter { it.startsOn <= d }.maxByOrNull { it.startsOn }

    /** The plan version in use on a day: the latest one starting on or before it. */
    fun planFor(d: String): Plan? = plans.filter { it.startsOn <= d }.maxByOrNull { it.startsOn }

    /** The day's planned items not eaten yet, each with whether it's skipped. */
    fun planned(d: String): List<Pair<PlanItem, Boolean>> {
        val plan = planFor(d) ?: return emptyList()
        val data = day(d)
        val eaten = data.entries.mapNotNull { it.planItemId }.toSet()
        val skipped = data.skips.filter { it.skipped }.map { it.planItemId }.toSet()
        val weekday = LocalDate.parse(d).dayOfWeek.value - 1  // 0 = Monday, like the server
        return plan.items.filter { it.weekday == weekday && it.id !in eaten }.map { it to (it.id in skipped) }
    }
}

private data class SyncRequest(
    val today: String, val entries: List<Entry>, val water: List<Water>, val days: List<DayChange>, val skips: List<SkipChange>,
)

private data class Rejected(val kind: String, val id: String?, val reason: String)
private data class SyncResponse(
    val serverTime: Long, val rejected: List<Rejected>, val library: Library, val plans: List<Plan>,
    val targets: List<Target>?, val days: List<DayData>,
)

fun Double.fmt(digits: Int = 1): String {
    val s = "%.${digits}f".format(this)
    return if (s.contains('.')) s.trimEnd('0').trimEnd('.') else s
}

fun newId(): String = UUID.randomUUID().toString()

// ---------- applying a change to the copy ----------

private fun Map<String, DayData>.withDay(d: String, f: (DayData) -> DayData): Map<String, DayData> =
    this + (d to f(this[d] ?: DayData.empty(d)))

private fun Map<String, DayData>.applyEntry(e: Entry): Map<String, DayData> {
    val without = mapValues { (_, d) -> if (d.entries.any { it.id == e.id }) d.copy(entries = d.entries.filter { it.id != e.id }) else d }
    if (e.deletedAt != null) return without
    return without.withDay(e.day) { d -> d.copy(entries = (d.entries + e).sortedWith(compareBy({ it.time }, { it.createdAt }))) }
}

private fun Map<String, DayData>.applyWater(w: Water): Map<String, DayData> {
    val without = mapValues { (_, d) -> if (d.water.any { it.id == w.id }) d.copy(water = d.water.filter { it.id != w.id }) else d }
    if (w.deletedAt != null) return without
    return without.withDay(w.day) { d -> d.copy(water = (d.water + w).sortedBy { it.createdAt }) }
}

private fun Map<String, DayData>.applyDay(c: DayChange) = withDay(c.day) { it.copy(complete = c.complete, completeUpdatedAt = c.updatedAt) }

private fun Map<String, DayData>.applySkip(c: SkipChange) = withDay(c.day) { d ->
    d.copy(skips = d.skips.filter { it.planItemId != c.planItemId } + Skip(c.planItemId, c.skipped, c.updatedAt))
}

private fun Map<String, DayData>.applyAll(o: Outbox): Map<String, DayData> {
    var days = this
    o.entries.values.forEach { days = days.applyEntry(it) }
    o.water.values.forEach { days = days.applyWater(it) }
    o.days.values.forEach { days = days.applyDay(it) }
    o.skips.values.forEach { days = days.applySkip(it) }
    return days
}

// ---------- the store ----------

/** The phone's food data: one copy for the whole app (screen and background sync), saved to food.json. */
object FoodRepo {
    private const val TAG = "TrainingSync"
    private val gson: Gson = GsonBuilder().setFieldNamingPolicy(FieldNamingPolicy.LOWER_CASE_WITH_UNDERSCORES).create()
    private val _state = MutableStateFlow(FoodState())
    val state: StateFlow<FoodState> get() = _state
    private var file: File? = null
    private val syncLock = Mutex()
    @Volatile private var syncAgain = false

    @Synchronized
    fun init(context: Context) {
        if (file != null) return
        val f = File(context.applicationContext.filesDir, "food.json")
        file = f
        if (f.exists()) {
            try {
                gson.fromJson(f.readText(), FoodState::class.java)?.let { _state.value = it.copy(syncing = false) }
            } catch (e: Exception) {
                Log.w(TAG, "Couldn't read food.json; starting empty (the next sync refills it).", e)
            }
        }
    }

    @Synchronized
    private fun update(change: (FoodState) -> FoodState) {
        val next = change(_state.value)
        _state.value = next
        val f = file ?: return
        val tmp = File(f.parentFile, "food.json.tmp")
        tmp.writeText(gson.toJson(next.copy(syncing = false)))
        if (!tmp.renameTo(f)) { f.delete(); tmp.renameTo(f) }
    }

    // ----- changes made on the phone -----

    fun saveEntry(e: Entry) = update { s ->
        s.copy(outbox = s.outbox.copy(entries = s.outbox.entries + (e.id to e)), days = s.days.applyEntry(e))
    }

    fun deleteEntry(e: Entry) = now().let { t -> saveEntry(e.copy(updatedAt = t, deletedAt = t)) }

    fun addWater(day: String, flOz: Double) = now().let { t ->
        val w = Water(newId(), day, flOz, t, t)
        update { s -> s.copy(outbox = s.outbox.copy(water = s.outbox.water + (w.id to w)), days = s.days.applyWater(w)) }
    }

    fun removeWater(w: Water) = now().let { t ->
        val gone = w.copy(updatedAt = t, deletedAt = t)
        update { s -> s.copy(outbox = s.outbox.copy(water = s.outbox.water + (w.id to gone)), days = s.days.applyWater(gone)) }
    }

    fun setComplete(day: String, complete: Boolean) {
        val c = DayChange(day, complete, now())
        update { s -> s.copy(outbox = s.outbox.copy(days = s.outbox.days + (day to c)), days = s.days.applyDay(c)) }
    }

    fun setSkipped(day: String, item: PlanItem, skipped: Boolean) {
        val c = SkipChange(day, item.id, skipped, now())
        update { s -> s.copy(outbox = s.outbox.copy(skips = s.outbox.skips + ("$day/${item.id}" to c)), days = s.days.applySkip(c)) }
    }

    /** "Ate it": log a planned item as planned, linked to it. */
    fun ateIt(day: String, item: PlanItem) {
        val s = _state.value
        val food = item.foodId?.let { id -> s.library.foods.find { it.id == id } }
        val t = now()
        val n = item.nutrition
        saveEntry(Entry(
            id = newId(), day = day, slot = item.slot, time = item.time,
            foodId = item.foodId, mealId = item.mealId, planItemId = item.id,
            name = item.name, brand = item.brand,
            servingName = if (item.mealId != null) "portion" else food?.servingName ?: item.amount,
            servingGrams = if (item.mealId != null) null else food?.servingGrams,
            quantity = item.quantity, unit = item.unit,
            kcal = n.kcal, proteinG = n.proteinG, carbsG = n.carbsG, fatG = n.fatG,
            createdAt = t, updatedAt = t,
        ))
    }

    private fun now() = System.currentTimeMillis()

    // ----- syncing -----

    /** Sync in the background; if a sync is already running, run one more after it (for changes made meanwhile). */
    fun requestSync(scope: CoroutineScope) {
        if (syncLock.isLocked) { syncAgain = true; return }
        scope.launch(Dispatchers.IO) {
            do {
                syncAgain = false
                try { sync() } catch (e: Exception) { Log.w(TAG, "Food sync failed", e) }
            } while (syncAgain)
        }
    }

    /** One sync. Returns a short message for the screen or the log; never throws for a network problem. */
    suspend fun sync(client: ServerClient = ServerClient()): String = syncLock.withLock {
        if (!client.configured) return "No server address or upload key in this build."
        val sent = _state.value.outbox
        update { it.copy(syncing = true) }
        val message = try {
            val today = LocalDate.now()
            val body = gson.toJson(SyncRequest(today.toString(), sent.entries.values.toList(), sent.water.values.toList(),
                sent.days.values.toList(), sent.skips.values.toList()))
            val resp = gson.fromJson(client.foodSync(body), SyncResponse::class.java)
            val first = today.minusDays(WINDOW_DAYS).toString()
            update { cur ->
                val left = cur.outbox.minus(sent)
                val fresh = resp.days.associateBy { it.day }.applyAll(left).filterKeys { it >= first }
                cur.copy(library = resp.library, plans = resp.plans, targets = resp.targets ?: emptyList(), days = fresh,
                    outbox = left, lastSyncAt = now())
            }
            if (resp.rejected.isEmpty()) "Synced with the PC."
            else "Synced, but the PC refused ${resp.rejected.size} change(s): " + resp.rejected.joinToString("; ") { it.reason }
        } catch (e: java.io.IOException) {
            "Not synced: couldn't reach the PC. Changes are saved on the phone and will go later."
        } catch (e: Exception) {
            Log.w(TAG, "Food sync failed", e)
            "Not synced: ${e.javaClass.simpleName}: ${e.message}"
        }
        update { it.copy(syncing = false, syncMessage = message) }
        message
    }
}
