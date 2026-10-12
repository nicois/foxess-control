/**
 * FoxESS Control — custom Lovelace card.
 *
 * Renders smart charge / discharge status with a battery gauge
 * and progress bars showing time elapsed vs goal completion.
 *
 * Usage:
 *   type: custom:foxess-control-card
 *   # Optional overrides (auto-discovered by default):
 *   # operations_entity: sensor.foxess_smart_operations
 *   # soc_entity: sensor.foxess_battery_soc
 *   # quick_durations: [1, 2]            # "Start now" buttons, in hours
 *   # default_charge_target: 100         # pre-filled charge target (%)
 *   # default_discharge_min_soc: 10      # pre-filled discharge floor (%)
 *   # replace_conflicts: false           # pass replace_conflicts to the actions
 */

const CARD_VERSION = "1.7.0";

// Freshness logic shared with foxess-overview-card.js, so the two cards
// cannot drift apart on what "stale" means.  Imported dynamically with this
// module's own `?v=` query propagated: HA serves these files with a
// one-month Cache-Control, so a query-less sibling would stay pinned in
// browser caches after an upgrade while the card around it was refetched.
const _FX_CACHE_QUERY = new URL(import.meta.url).search;
const {
  STALE_AFTER: _STALE_AFTER,
  ageSeconds: _ageSeconds,
  formatAge: _formatAge,
  isStaleAge: _isStaleAge,
  staleReason: _staleReason,
  STALE_BANNER_CSS: _STALE_BANNER_CSS,
  staleDimCss: _staleDimCss,
} = await import(
  new URL("./foxess-stale.js" + _FX_CACHE_QUERY, import.meta.url).href
);

// How long the card waits for a cancel to visibly take effect before it
// stops saying "cancelling" and tells the user nothing came back.  Bounded
// on purpose: a card stuck on "cancelling…" forever would be a new bug, not
// a fix for the old one.  Instances expose this as `_cancelAckTimeoutMs` so
// tests can shorten it.
const CANCEL_ACK_TIMEOUT_MS = 15000;

// -- i18n --------------------------------------------------------------------

const TRANSLATIONS = {
  en: {
    title: "FoxESS Control",
    smart_charge: "Smart Charge",
    charge_scheduled: "Charge Scheduled",
    charge_deferred: "Charge Deferred",
    smart_discharge: "Smart Discharge",
    discharge_scheduled: "Discharge Scheduled",
    discharge_suspended: "Discharge Suspended",
    discharge_deferred: "Discharge Deferred",
    window: "Window",
    power: "Power",
    target: "Target",
    min_soc: "Min SoC",
    feedin: "Feed-in",
    no_active: "No active operations",
    idle_hint: "Call <b>smart_charge</b> or <b>smart_discharge</b> to begin",
    progress: "Progress",
    soc: "SoC",
    time: "Time",
    energy: "Energy",
    starts_in: "starts in {0}",
    defers_in: "discharges in {0}",
    slack: "slack",
    ending: "ending",
    kwh_left: "{0} kWh left",
    dur_hm: "{0}h {1}m",
    dur_h: "{0}h",
    dur_m: "{0}m",
    tip_soc_charge: "{0}% of {1}% target — {2}% remaining",
    tip_soc_discharge: "{0}% of {1}% minimum — {2}% above min",
    tip_time: "{0} elapsed of {1} — {2} remaining",
    tip_energy: "{0} of {1} kWh — {2} kWh remaining",
    tip_energy_ahead: "{0} kWh ahead of schedule",
    tip_energy_behind: "{0} kWh behind schedule",
    tip_power_active: "{0} of {1} max",
    tip_power_deferred: "Self-use — no forced export",
    tip_power_suspended: "Suspended — protecting min SoC",
    tip_power_charge_deferred: "Deferred — waiting for optimal time",
    self_use: "Self-use",
    deferred_reason: "reason",
    safety_floor: "safety floor",
    floor_clamping_tooltip: "Raising paced power to prevent grid import (C-001)",
    safety_floor_explainer:
      "Minimum discharge power. Computed as peak household load ({peak}) × 1.5, so the battery can cover sudden load spikes without pulling from the grid.",
    clamp_active_tooltip: "Hardware export limiter is capping grid export at this value",
    btn_cancel: "Cancel",
    btn_confirm_cancel: "Confirm cancel?",
    btn_charge: "Charge",
    btn_discharge: "Discharge",
    btn_cancelling: "Cancelling…",
    stale_disconnected: "No connection to Home Assistant — readings {age} old",
    stale_data: "Inverter data stale — last update {age} ago",
    stale_controls_disabled: "Controls unavailable until the connection is back",
    cancel_failed: "Cancel did not reach Home Assistant — tap Cancel to retry",
    cancel_unconfirmed: "Cancel sent, but nothing has come back yet — check the integration",
    btn_start: "Start",
    btn_back: "Back",
    start_now: "Start now",
    or_schedule: "Or schedule",
    hour_one: "1 hour",
    hours_n: "{0} hours",
    quick_hint: "Full power until the time is up or the battery limit is reached.",
    label_start: "Start",
    label_end: "End",
    past_midnight: "Would run past midnight",
    err_times: "Set a start and end time.",
    err_order: "End must be after start, on the same day.",
    err_max: "The window can be at most 4 hours.",
    err_soc: "Enter a battery level from {0} to 100%.",
  },
  de: {
    title: "FoxESS Steuerung",
    smart_charge: "Intelligentes Laden",
    charge_scheduled: "Laden geplant",
    charge_deferred: "Laden verzögert",
    smart_discharge: "Intelligente Entladung",
    discharge_scheduled: "Entladung geplant",
    discharge_suspended: "Entladung pausiert",
    discharge_deferred: "Entladung verzögert",
    window: "Zeitfenster",
    power: "Leistung",
    target: "Ziel",
    min_soc: "Min. SoC",
    feedin: "Einspeisung",
    no_active: "Keine aktiven Vorgänge",
    idle_hint: "Starte <b>smart_charge</b> oder <b>smart_discharge</b>",
    progress: "Fortschritt",
    soc: "SoC",
    time: "Zeit",
    energy: "Energie",
    starts_in: "startet in {0}",
    defers_in: "Entladung in {0}",
    slack: "Puffer",
    ending: "endet",
    kwh_left: "{0} kWh verbl.",
    dur_hm: "{0} Std. {1} Min.",
    dur_h: "{0} Std.",
    dur_m: "{0} Min.",
    tip_soc_charge: "{0}% von {1}% Ziel — {2}% verbleibend",
    tip_soc_discharge: "{0}% von {1}% Minimum — {2}% über Min.",
    tip_time: "{0} vergangen von {1} — {2} verbleibend",
    tip_energy: "{0} von {1} kWh — {2} kWh verbleibend",
    tip_energy_ahead: "{0} kWh vor dem Zeitplan",
    tip_energy_behind: "{0} kWh hinter dem Zeitplan",
    tip_power_active: "{0} von {1} max.",
    tip_power_deferred: "Eigenverbrauch — kein Zwangsexport",
    tip_power_suspended: "Pausiert — min. SoC schützen",
    tip_power_charge_deferred: "Verzögert — optimale Zeit abwarten",
    self_use: "Eigenverbr.",
    deferred_reason: "Grund",
    safety_floor: "Sicherheitsmindestleistung",
    floor_clamping_tooltip: "Grundleistung wird angehoben, um Netzeinspeisung zu verhindern (C-001)",
    safety_floor_explainer:
      "Mindestentladeleistung. Berechnet als Spitzen-Haushaltslast ({peak}) × 1,5, damit die Batterie plötzliche Lastspitzen ohne Netzbezug abdeckt.",
    clamp_active_tooltip: "Die Hardware-Exportsperre begrenzt die Netzeinspeisung auf diesen Wert",
    btn_cancel: "Abbrechen",
    btn_confirm_cancel: "Abbrechen bestätigen?",
    btn_charge: "Laden",
    btn_discharge: "Entladen",
    btn_cancelling: "Wird abgebrochen…",
    stale_disconnected: "Keine Verbindung zu Home Assistant — Werte {age} alt",
    stale_data: "Wechselrichterdaten veraltet — letzte Aktualisierung vor {age}",
    stale_controls_disabled: "Bedienelemente gesperrt, bis die Verbindung wieder besteht",
    cancel_failed: "Abbruch hat Home Assistant nicht erreicht — zum Wiederholen auf Abbrechen tippen",
    cancel_unconfirmed: "Abbruch gesendet, aber noch keine Rückmeldung — Integration prüfen",
    btn_start: "Starten",
    btn_back: "Zurück",
    start_now: "Jetzt starten",
    or_schedule: "Oder planen",
    hour_one: "1 Stunde",
    hours_n: "{0} Stunden",
    quick_hint: "Volle Leistung, bis die Zeit abgelaufen ist oder das Batterielimit erreicht wird.",
    label_start: "Beginn",
    label_end: "Ende",
    past_midnight: "Würde über Mitternacht hinaus laufen",
    err_times: "Start- und Endzeit festlegen.",
    err_order: "Das Ende muss nach dem Beginn am selben Tag liegen.",
    err_max: "Das Zeitfenster darf höchstens 4 Stunden lang sein.",
    err_soc: "Einen Ladestand von {0} bis 100 % eingeben.",
  },
  fr: {
    title: "FoxESS Contrôle",
    smart_charge: "Charge intelligente",
    charge_scheduled: "Charge programmée",
    charge_deferred: "Charge différée",
    smart_discharge: "Décharge intelligente",
    discharge_scheduled: "Décharge programmée",
    discharge_suspended: "Décharge suspendue",
    discharge_deferred: "Décharge différée",
    window: "Fenêtre",
    power: "Puissance",
    target: "Objectif",
    min_soc: "SoC min",
    feedin: "Injection",
    no_active: "Aucune opération active",
    idle_hint: "Appelez <b>smart_charge</b> ou <b>smart_discharge</b> pour commencer",
    progress: "Progression",
    soc: "SoC",
    time: "Temps",
    energy: "Énergie",
    starts_in: "commence dans {0}",
    defers_in: "décharge dans {0}",
    slack: "marge",
    ending: "fin",
    kwh_left: "{0} kWh restants",
    dur_hm: "{0}h {1}min",
    dur_h: "{0}h",
    dur_m: "{0}min",
    tip_soc_charge: "{0}% sur {1}% cible — {2}% restants",
    tip_soc_discharge: "{0}% sur {1}% minimum — {2}% au-dessus du min.",
    tip_time: "{0} écoulé sur {1} — {2} restant",
    tip_energy: "{0} sur {1} kWh — {2} kWh restants",
    tip_energy_ahead: "{0} kWh en avance",
    tip_energy_behind: "{0} kWh en retard",
    tip_power_active: "{0} sur {1} max",
    tip_power_deferred: "Auto-consommation — pas d'export forcé",
    tip_power_suspended: "Suspendu — protection SoC min.",
    tip_power_charge_deferred: "Différée — en attente du moment optimal",
    self_use: "Auto-conso.",
    deferred_reason: "raison",
    safety_floor: "plancher de sécurité",
    floor_clamping_tooltip: "Augmente la puissance pour éviter l'importation depuis le réseau (C-001)",
    safety_floor_explainer:
      "Puissance de décharge minimale. Calculée comme pic de consommation foyer ({peak}) × 1,5, pour couvrir les pics de charge sans importer depuis le réseau.",
    clamp_active_tooltip: "Le limiteur matériel plafonne l'injection réseau à cette valeur",
    btn_cancel: "Annuler",
    btn_confirm_cancel: "Confirmer l'annulation ?",
    btn_charge: "Charger",
    btn_discharge: "Décharger",
    btn_cancelling: "Annulation…",
    stale_disconnected: "Aucune connexion à Home Assistant — données vieilles de {age}",
    stale_data: "Données de l’onduleur obsolètes — dernière mise à jour il y a {age}",
    stale_controls_disabled: "Commandes indisponibles jusqu’au retour de la connexion",
    cancel_failed: "L’annulation n’a pas atteint Home Assistant — appuyez sur Annuler pour réessayer",
    cancel_unconfirmed: "Annulation envoyée, mais aucune réponse pour l’instant — vérifiez l’intégration",
    btn_start: "Démarrer",
    btn_back: "Retour",
    start_now: "Démarrer maintenant",
    or_schedule: "Ou planifier",
    hour_one: "1 heure",
    hours_n: "{0} heures",
    quick_hint: "Pleine puissance jusqu’à la fin du délai ou jusqu’à la limite de la batterie.",
    label_start: "Début",
    label_end: "Fin",
    past_midnight: "Dépasserait minuit",
    err_times: "Indiquez une heure de début et de fin.",
    err_order: "La fin doit suivre le début, le même jour.",
    err_max: "La plage peut durer 4 heures au maximum.",
    err_soc: "Saisissez un niveau de batterie de {0} à 100 %.",
  },
  nl: {
    title: "FoxESS Besturing",
    smart_charge: "Slim laden",
    charge_scheduled: "Laden gepland",
    charge_deferred: "Laden uitgesteld",
    smart_discharge: "Slim ontladen",
    discharge_scheduled: "Ontladen gepland",
    discharge_suspended: "Ontladen gepauzeerd",
    discharge_deferred: "Ontlading uitgesteld",
    window: "Tijdvenster",
    power: "Vermogen",
    target: "Doel",
    min_soc: "Min SoC",
    feedin: "Teruglevering",
    no_active: "Geen actieve bewerkingen",
    idle_hint: "Start <b>smart_charge</b> of <b>smart_discharge</b>",
    progress: "Voortgang",
    soc: "SoC",
    time: "Tijd",
    energy: "Energie",
    starts_in: "start over {0}",
    defers_in: "ontlading over {0}",
    slack: "speling",
    ending: "eindigt",
    kwh_left: "{0} kWh over",
    dur_hm: "{0}u {1}m",
    dur_h: "{0}u",
    dur_m: "{0}m",
    tip_soc_charge: "{0}% van {1}% doel — {2}% resterend",
    tip_soc_discharge: "{0}% van {1}% minimum — {2}% boven min.",
    tip_time: "{0} verstreken van {1} — {2} resterend",
    tip_energy: "{0} van {1} kWh — {2} kWh resterend",
    tip_energy_ahead: "{0} kWh voor op schema",
    tip_energy_behind: "{0} kWh achter op schema",
    tip_power_active: "{0} van {1} max.",
    tip_power_deferred: "Eigenverbruik — geen gedwongen export",
    tip_power_suspended: "Onderbroken — min. SoC beschermen",
    tip_power_charge_deferred: "Uitgesteld — wachten op optimaal moment",
    self_use: "Eigenverbr.",
    deferred_reason: "reden",
    safety_floor: "veiligheidsondergrens",
    floor_clamping_tooltip: "Vermogen wordt verhoogd om netimport te voorkomen (C-001)",
    safety_floor_explainer:
      "Minimale ontlaadkracht. Berekend als piekbelasting woning ({peak}) × 1,5, zodat de batterij plotse piekbelastingen dekt zonder netimport.",
    clamp_active_tooltip: "De hardware-exportlimiter beperkt de netinjectie tot deze waarde",
    btn_cancel: "Annuleren",
    btn_confirm_cancel: "Annulering bevestigen?",
    btn_charge: "Laden",
    btn_discharge: "Ontladen",
    btn_cancelling: "Annuleren…",
    stale_disconnected: "Geen verbinding met Home Assistant — waarden {age} oud",
    stale_data: "Omvormergegevens verouderd — laatste update {age} geleden",
    stale_controls_disabled: "Bediening niet beschikbaar tot de verbinding terug is",
    cancel_failed: "Annulering bereikte Home Assistant niet — tik op Annuleren om opnieuw te proberen",
    cancel_unconfirmed: "Annulering verzonden, maar nog geen reactie — controleer de integratie",
    btn_start: "Starten",
    btn_back: "Terug",
    start_now: "Nu starten",
    or_schedule: "Of plannen",
    hour_one: "1 uur",
    hours_n: "{0} uur",
    quick_hint: "Vol vermogen tot de tijd om is of de batterijlimiet is bereikt.",
    label_start: "Begin",
    label_end: "Einde",
    past_midnight: "Zou na middernacht doorlopen",
    err_times: "Stel een begin- en eindtijd in.",
    err_order: "Het einde moet na het begin liggen, op dezelfde dag.",
    err_max: "Het venster mag maximaal 4 uur zijn.",
    err_soc: "Voer een batterijniveau in van {0} tot 100%.",
  },
  es: {
    title: "FoxESS Control",
    smart_charge: "Carga inteligente",
    charge_scheduled: "Carga programada",
    charge_deferred: "Carga diferida",
    smart_discharge: "Descarga inteligente",
    discharge_scheduled: "Descarga programada",
    discharge_suspended: "Descarga suspendida",
    discharge_deferred: "Descarga diferida",
    window: "Ventana",
    power: "Potencia",
    target: "Objetivo",
    min_soc: "SoC mín",
    feedin: "Inyección",
    no_active: "Sin operaciones activas",
    idle_hint: "Llame a <b>smart_charge</b> o <b>smart_discharge</b> para iniciar",
    progress: "Progreso",
    soc: "SoC",
    time: "Tiempo",
    energy: "Energía",
    starts_in: "comienza en {0}",
    defers_in: "descarga en {0}",
    slack: "margen",
    ending: "finalizando",
    kwh_left: "{0} kWh restantes",
    dur_hm: "{0}h {1}min",
    dur_h: "{0}h",
    dur_m: "{0}min",
    tip_soc_charge: "{0}% de {1}% objetivo — {2}% restante",
    tip_soc_discharge: "{0}% de {1}% mínimo — {2}% sobre mín.",
    tip_time: "{0} transcurrido de {1} — {2} restante",
    tip_energy: "{0} de {1} kWh — {2} kWh restantes",
    tip_energy_ahead: "{0} kWh adelantado",
    tip_energy_behind: "{0} kWh atrasado",
    tip_power_active: "{0} de {1} máx.",
    tip_power_deferred: "Autoconsumo — sin exportación forzada",
    tip_power_suspended: "Suspendido — protegiendo SoC mín.",
    tip_power_charge_deferred: "Diferida — esperando momento óptimo",
    self_use: "Autocons.",
    deferred_reason: "motivo",
    safety_floor: "mínimo de seguridad",
    floor_clamping_tooltip: "Se eleva la potencia para evitar importación de la red (C-001)",
    safety_floor_explainer:
      "Potencia mínima de descarga. Calculada como pico de consumo doméstico ({peak}) × 1,5, para cubrir picos súbitos sin importar de la red.",
    clamp_active_tooltip: "El limitador hardware está limitando la exportación a este valor",
    btn_cancel: "Cancelar",
    btn_confirm_cancel: "¿Confirmar cancelación?",
    btn_charge: "Cargar",
    btn_discharge: "Descargar",
    btn_cancelling: "Cancelando…",
    stale_disconnected: "Sin conexión con Home Assistant — datos de hace {age}",
    stale_data: "Datos del inversor obsoletos — última actualización hace {age}",
    stale_controls_disabled: "Controles no disponibles hasta que vuelva la conexión",
    cancel_failed: "La cancelación no llegó a Home Assistant — pulsa Cancelar para reintentar",
    cancel_unconfirmed: "Cancelación enviada, pero aún sin respuesta — comprueba la integración",
    btn_start: "Iniciar",
    btn_back: "Atrás",
    start_now: "Iniciar ahora",
    or_schedule: "O programar",
    hour_one: "1 hora",
    hours_n: "{0} horas",
    quick_hint: "Potencia máxima hasta que acabe el tiempo o se alcance el límite de la batería.",
    label_start: "Inicio",
    label_end: "Fin",
    past_midnight: "Pasaría de la medianoche",
    err_times: "Indica una hora de inicio y de fin.",
    err_order: "El fin debe ser posterior al inicio, el mismo día.",
    err_max: "La franja puede durar como máximo 4 horas.",
    err_soc: "Introduce un nivel de batería de {0} a 100 %.",
  },
  it: {
    title: "FoxESS Controllo",
    smart_charge: "Ricarica intelligente",
    charge_scheduled: "Ricarica programmata",
    charge_deferred: "Ricarica differita",
    smart_discharge: "Scarica intelligente",
    discharge_scheduled: "Scarica programmata",
    discharge_suspended: "Scarica sospesa",
    discharge_deferred: "Scarica differita",
    window: "Finestra",
    power: "Potenza",
    target: "Obiettivo",
    min_soc: "SoC min",
    feedin: "Immissione",
    no_active: "Nessuna operazione attiva",
    idle_hint: "Avvia <b>smart_charge</b> o <b>smart_discharge</b> per iniziare",
    progress: "Progresso",
    soc: "SoC",
    time: "Tempo",
    energy: "Energia",
    starts_in: "inizia tra {0}",
    defers_in: "scarica tra {0}",
    slack: "margine",
    ending: "in chiusura",
    kwh_left: "{0} kWh rimasti",
    dur_hm: "{0}h {1}min",
    dur_h: "{0}h",
    dur_m: "{0}min",
    tip_soc_charge: "{0}% di {1}% obiettivo — {2}% rimanente",
    tip_soc_discharge: "{0}% di {1}% minimo — {2}% sopra min.",
    tip_time: "{0} trascorso di {1} — {2} rimanente",
    tip_energy: "{0} di {1} kWh — {2} kWh rimanenti",
    tip_energy_ahead: "{0} kWh in anticipo",
    tip_energy_behind: "{0} kWh in ritardo",
    tip_power_active: "{0} di {1} max",
    tip_power_deferred: "Autoconsumo — nessun export forzato",
    tip_power_suspended: "Sospeso — protezione SoC min.",
    tip_power_charge_deferred: "Differita — in attesa del momento ottimale",
    self_use: "Autocons.",
    deferred_reason: "motivo",
    safety_floor: "limite di sicurezza",
    floor_clamping_tooltip: "Potenza aumentata per evitare prelievo dalla rete (C-001)",
    safety_floor_explainer:
      "Potenza minima di scarica. Calcolata come picco di consumo casa ({peak}) × 1,5, per coprire picchi improvvisi senza prelevare dalla rete.",
    clamp_active_tooltip: "Il limitatore hardware sta limitando l'esportazione a questo valore",
    btn_cancel: "Annulla",
    btn_confirm_cancel: "Confermare annullamento?",
    btn_charge: "Carica",
    btn_discharge: "Scarica",
    btn_cancelling: "Annullamento…",
    stale_disconnected: "Nessuna connessione a Home Assistant — dati vecchi di {age}",
    stale_data: "Dati dell’inverter obsoleti — ultimo aggiornamento {age} fa",
    stale_controls_disabled: "Comandi non disponibili fino al ritorno della connessione",
    cancel_failed: "L’annullamento non ha raggiunto Home Assistant — tocca Annulla per riprovare",
    cancel_unconfirmed: "Annullamento inviato, ma nessuna risposta finora — controlla l’integrazione",
    btn_start: "Avvia",
    btn_back: "Indietro",
    start_now: "Avvia ora",
    or_schedule: "Oppure pianifica",
    hour_one: "1 ora",
    hours_n: "{0} ore",
    quick_hint: "Piena potenza fino allo scadere del tempo o al limite della batteria.",
    label_start: "Inizio",
    label_end: "Fine",
    past_midnight: "Supererebbe la mezzanotte",
    err_times: "Imposta un orario di inizio e di fine.",
    err_order: "La fine deve essere dopo l’inizio, nello stesso giorno.",
    err_max: "La finestra può durare al massimo 4 ore.",
    err_soc: "Inserisci un livello di batteria da {0} a 100%.",
  },
  pl: {
    title: "FoxESS Sterowanie",
    smart_charge: "Inteligentne ładowanie",
    charge_scheduled: "Ładowanie zaplanowane",
    charge_deferred: "Ładowanie odroczone",
    smart_discharge: "Inteligentne rozładowanie",
    discharge_scheduled: "Rozładowanie zaplanowane",
    discharge_suspended: "Rozładowanie wstrzymane",
    discharge_deferred: "Rozładowanie odroczone",
    window: "Okno czasowe",
    power: "Moc",
    target: "Cel",
    min_soc: "Min. SoC",
    feedin: "Oddawanie",
    no_active: "Brak aktywnych operacji",
    idle_hint: "Wywołaj <b>smart_charge</b> lub <b>smart_discharge</b>, aby rozpocząć",
    progress: "Postęp",
    soc: "SoC",
    time: "Czas",
    energy: "Energia",
    starts_in: "start za {0}",
    defers_in: "rozładowanie za {0}",
    slack: "zapas",
    ending: "kończy się",
    kwh_left: "{0} kWh pozostało",
    dur_hm: "{0} godz. {1} min",
    dur_h: "{0} godz.",
    dur_m: "{0} min",
    tip_soc_charge: "{0}% z {1}% celu — {2}% pozostało",
    tip_soc_discharge: "{0}% z {1}% minimum — {2}% powyżej min.",
    tip_time: "{0} minęło z {1} — {2} pozostało",
    tip_energy: "{0} z {1} kWh — {2} kWh pozostało",
    tip_energy_ahead: "{0} kWh przed harmonogramem",
    tip_energy_behind: "{0} kWh za harmonogramem",
    tip_power_active: "{0} z {1} maks.",
    tip_power_deferred: "Autokonsumpcja — brak wymuszonego eksportu",
    tip_power_suspended: "Wstrzymany — ochrona min. SoC",
    tip_power_charge_deferred: "Odroczone — oczekiwanie na optymalny czas",
    self_use: "Autokons.",
    deferred_reason: "powód",
    safety_floor: "próg bezpieczeństwa",
    floor_clamping_tooltip: "Zwiększono moc, aby uniknąć poboru z sieci (C-001)",
    safety_floor_explainer:
      "Minimalna moc rozładowania. Wyliczana jako szczyt zużycia domu ({peak}) × 1,5, aby bateria pokryła nagłe skoki bez poboru z sieci.",
    clamp_active_tooltip: "Ogranicznik sprzętowy limituje eksport do tej wartości",
    btn_cancel: "Anuluj",
    btn_confirm_cancel: "Potwierdzić anulowanie?",
    btn_charge: "Ładuj",
    btn_discharge: "Rozładuj",
    btn_cancelling: "Anulowanie…",
    stale_disconnected: "Brak połączenia z Home Assistant — dane starsze o {age}",
    stale_data: "Dane falownika przestarzałe — ostatnia aktualizacja {age} temu",
    stale_controls_disabled: "Sterowanie niedostępne do przywrócenia połączenia",
    cancel_failed: "Anulowanie nie dotarło do Home Assistant — naciśnij Anuluj, aby ponowić",
    cancel_unconfirmed: "Anulowanie wysłane, ale brak odpowiedzi — sprawdź integrację",
    btn_start: "Start",
    btn_back: "Wstecz",
    start_now: "Uruchom teraz",
    or_schedule: "Lub zaplanuj",
    hour_one: "1 godzina",
    hours_n: "{0} godz.",
    quick_hint: "Pełna moc do upływu czasu lub osiągnięcia limitu baterii.",
    label_start: "Początek",
    label_end: "Koniec",
    past_midnight: "Wykroczyłoby poza północ",
    err_times: "Ustaw godzinę początku i końca.",
    err_order: "Koniec musi być po początku, tego samego dnia.",
    err_max: "Okno może trwać najwyżej 4 godziny.",
    err_soc: "Wpisz poziom baterii od {0} do 100%.",
  },
  pt: {
    title: "FoxESS Controlo",
    smart_charge: "Carga inteligente",
    charge_scheduled: "Carga agendada",
    charge_deferred: "Carga adiada",
    smart_discharge: "Descarga inteligente",
    discharge_scheduled: "Descarga agendada",
    discharge_suspended: "Descarga suspensa",
    discharge_deferred: "Descarga adiada",
    window: "Janela",
    power: "Potência",
    target: "Objetivo",
    min_soc: "SoC mín",
    feedin: "Injeção",
    no_active: "Sem operações ativas",
    idle_hint: "Chame <b>smart_charge</b> ou <b>smart_discharge</b> para iniciar",
    progress: "Progresso",
    soc: "SoC",
    time: "Tempo",
    energy: "Energia",
    starts_in: "começa em {0}",
    defers_in: "descarga em {0}",
    slack: "folga",
    ending: "terminando",
    kwh_left: "{0} kWh restantes",
    dur_hm: "{0}h {1}min",
    dur_h: "{0}h",
    dur_m: "{0}min",
    tip_soc_charge: "{0}% de {1}% objetivo — {2}% restante",
    tip_soc_discharge: "{0}% de {1}% mínimo — {2}% acima do mín.",
    tip_time: "{0} decorrido de {1} — {2} restante",
    tip_energy: "{0} de {1} kWh — {2} kWh restantes",
    tip_energy_ahead: "{0} kWh adiantado",
    tip_energy_behind: "{0} kWh atrasado",
    tip_power_active: "{0} de {1} máx.",
    tip_power_deferred: "Autoconsumo — sem exportação forçada",
    tip_power_suspended: "Suspenso — protegendo SoC mín.",
    tip_power_charge_deferred: "Adiado — aguardando momento ideal",
    self_use: "Autocons.",
    deferred_reason: "motivo",
    safety_floor: "piso de segurança",
    floor_clamping_tooltip: "Potência elevada para evitar importação da rede (C-001)",
    safety_floor_explainer:
      "Potência mínima de descarga. Calculada como pico de consumo doméstico ({peak}) × 1,5, para cobrir picos sem importar da rede.",
    clamp_active_tooltip: "O limitador de hardware está a limitar a exportação a este valor",
    btn_cancel: "Cancelar",
    btn_confirm_cancel: "Confirmar cancelamento?",
    btn_charge: "Carregar",
    btn_discharge: "Descarregar",
    btn_cancelling: "A cancelar…",
    stale_disconnected: "Sem ligação ao Home Assistant — dados com {age}",
    stale_data: "Dados do inversor desatualizados — última atualização há {age}",
    stale_controls_disabled: "Controlos indisponíveis até a ligação regressar",
    cancel_failed: "O cancelamento não chegou ao Home Assistant — toque em Cancelar para tentar de novo",
    cancel_unconfirmed: "Cancelamento enviado, mas sem resposta ainda — verifique a integração",
    btn_start: "Iniciar",
    btn_back: "Voltar",
    start_now: "Iniciar agora",
    or_schedule: "Ou agendar",
    hour_one: "1 hora",
    hours_n: "{0} horas",
    quick_hint: "Potência máxima até o tempo acabar ou o limite da bateria ser atingido.",
    label_start: "Início",
    label_end: "Fim",
    past_midnight: "Passaria da meia-noite",
    err_times: "Defina uma hora de início e de fim.",
    err_order: "O fim tem de ser depois do início, no mesmo dia.",
    err_max: "A janela pode ter no máximo 4 horas.",
    err_soc: "Introduza um nível de bateria de {0} a 100%.",
  },
  "zh-hans": {
    title: "FoxESS 控制",
    smart_charge: "智能充电",
    charge_scheduled: "充电已计划",
    charge_deferred: "充电延迟",
    smart_discharge: "智能放电",
    discharge_scheduled: "放电已计划",
    discharge_suspended: "放电暂停",
    discharge_deferred: "放电延迟",
    window: "时段",
    power: "功率",
    target: "目标",
    min_soc: "最低电量",
    feedin: "馈网",
    no_active: "无进行中的操作",
    idle_hint: "调用 <b>smart_charge</b> 或 <b>smart_discharge</b> 开始",
    progress: "进度",
    soc: "电量",
    time: "时间",
    energy: "电量",
    starts_in: "{0}后开始",
    defers_in: "{0}后放电",
    slack: "余量",
    ending: "即将结束",
    kwh_left: "剩余 {0} kWh",
    dur_hm: "{0}时{1}分",
    dur_h: "{0}时",
    dur_m: "{0}分",
    tip_soc_charge: "{0}% / {1}% 目标 — 剩余 {2}%",
    tip_soc_discharge: "{0}% / {1}% 最低 — 高于最低 {2}%",
    tip_time: "已过 {0} / 共 {1} — 剩余 {2}",
    tip_energy: "{0} / {1} kWh — 剩余 {2} kWh",
    tip_energy_ahead: "超前计划 {0} kWh",
    tip_energy_behind: "落后计划 {0} kWh",
    tip_power_active: "{0} / 最大 {1}",
    tip_power_deferred: "自用模式 — 无强制输出",
    tip_power_suspended: "暂停 — 保护最低电量",
    tip_power_charge_deferred: "延迟 — 等待最佳时间",
    self_use: "自用",
    deferred_reason: "原因",
    safety_floor: "安全下限",
    floor_clamping_tooltip: "提高分配功率以防止电网导入 (C-001)",
    safety_floor_explainer:
      "最小放电功率。按家庭峰值负载 ({peak}) × 1.5 计算,保证电池可覆盖突发负载尖峰而不从电网导入。",
    clamp_active_tooltip: "硬件限制器将馈网限制在此值",
    btn_cancel: "取消",
    btn_confirm_cancel: "确认取消？",
    btn_charge: "充电",
    btn_discharge: "放电",
    btn_cancelling: "正在取消…",
    stale_disconnected: "无法连接 Home Assistant — 数据为 {age}前",
    stale_data: "逆变器数据过时 — 最后更新于 {age}前",
    stale_controls_disabled: "连接恢复前无法操作",
    cancel_failed: "取消未送达 Home Assistant — 请再次点击取消重试",
    cancel_unconfirmed: "已发送取消，但尚无响应 — 请检查集成",
    btn_start: "开始",
    btn_back: "返回",
    start_now: "立即开始",
    or_schedule: "或定时",
    hour_one: "1 小时",
    hours_n: "{0} 小时",
    quick_hint: "以最大功率运行，直到时间结束或达到电池限值。",
    label_start: "开始",
    label_end: "结束",
    past_midnight: "将跨过午夜",
    err_times: "请设置开始和结束时间。",
    err_order: "结束时间必须晚于开始时间，且在同一天。",
    err_max: "时间窗最长为 4 小时。",
    err_soc: "请输入 {0} 到 100% 之间的电量。",
  },
  ja: {
    title: "FoxESS コントロール",
    smart_charge: "スマート充電",
    charge_scheduled: "充電予定",
    charge_deferred: "充電遅延中",
    smart_discharge: "スマート放電",
    discharge_scheduled: "放電予定",
    discharge_suspended: "放電一時停止",
    discharge_deferred: "放電遅延中",
    window: "時間帯",
    power: "電力",
    target: "目標",
    min_soc: "最低残量",
    feedin: "売電",
    no_active: "実行中の操作なし",
    idle_hint: "<b>smart_charge</b> または <b>smart_discharge</b> を呼び出して開始",
    progress: "進捗",
    soc: "残量",
    time: "時間",
    energy: "電力量",
    starts_in: "{0}後に開始",
    defers_in: "{0}後に放電",
    slack: "余裕",
    ending: "終了間近",
    kwh_left: "残り {0} kWh",
    dur_hm: "{0}時間{1}分",
    dur_h: "{0}時間",
    dur_m: "{0}分",
    tip_soc_charge: "{0}% / {1}% 目標 — 残り {2}%",
    tip_soc_discharge: "{0}% / {1}% 最低 — 最低より {2}% 上",
    tip_time: "経過 {0} / 全体 {1} — 残り {2}",
    tip_energy: "{0} / {1} kWh — 残り {2} kWh",
    tip_energy_ahead: "スケジュールより {0} kWh 先行",
    tip_energy_behind: "スケジュールより {0} kWh 遅延",
    tip_power_active: "{0} / 最大 {1}",
    tip_power_deferred: "自家消費モード — 強制輸出なし",
    tip_power_suspended: "一時停止 — 最低SoC保護中",
    tip_power_charge_deferred: "遅延中 — 最適なタイミングを待機",
    self_use: "自家消費",
    deferred_reason: "理由",
    safety_floor: "安全下限",
    floor_clamping_tooltip: "ペース電力を引き上げて系統インポートを防止 (C-001)",
    safety_floor_explainer:
      "最小放電電力。家庭ピーク負荷 ({peak}) × 1.5 で計算。急な負荷スパイクを系統からの電力輸入なしでカバーするため。",
    clamp_active_tooltip: "ハードウェア制限器が系統送電をこの値に制限しています",
    btn_cancel: "キャンセル",
    btn_confirm_cancel: "キャンセルしますか？",
    btn_charge: "充電",
    btn_discharge: "放電",
    btn_cancelling: "キャンセル中…",
    stale_disconnected: "Home Assistant に接続できません — {age}前の値",
    stale_data: "インバーターのデータが古い — 最終更新 {age}前",
    stale_controls_disabled: "接続が回復するまで操作できません",
    cancel_failed: "キャンセルが Home Assistant に届きませんでした — もう一度キャンセルを押してください",
    cancel_unconfirmed: "キャンセルを送信しましたが応答がありません — 統合を確認してください",
    btn_start: "開始",
    btn_back: "戻る",
    start_now: "今すぐ開始",
    or_schedule: "または予約",
    hour_one: "1 時間",
    hours_n: "{0} 時間",
    quick_hint: "時間切れまたはバッテリーの上限に達するまでフルパワーで動作します。",
    label_start: "開始",
    label_end: "終了",
    past_midnight: "深夜 0 時をまたぎます",
    err_times: "開始時刻と終了時刻を設定してください。",
    err_order: "終了は同じ日の開始より後にしてください。",
    err_max: "時間帯は最長 4 時間です。",
    err_soc: "{0}〜100% のバッテリー残量を入力してください。",
  },
};

function _getStrings(lang) {
  if (!lang) return TRANSLATIONS.en;
  const lc = lang.toLowerCase();
  // Try exact match (e.g. "de"), then base language (e.g. "de" from "de-AT")
  return TRANSLATIONS[lc] || TRANSLATIONS[lc.split("-")[0]] || TRANSLATIONS.en;
}

const _pad2 = (n) => String(n).padStart(2, "0");
const _hm = (d) => `${_pad2(d.getHours())}:${_pad2(d.getMinutes())}`;
const _toMin = (t) => {
  const [h, m] = String(t).split(":").map(Number);
  return h * 60 + m;
};
const _esc = (s) =>
  String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

class FoxESSControlCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
    this._hass = null;
    this._expandedTips = new Set();
    this._cancelConfirm = false;
    this._cancelTimer = null;
    // Cancel acknowledgement state.  `_cancelPending` is the transient
    // "in flight" signal, `_cancelWatch` the session fingerprint it is
    // waiting to see change, `_cancelNotice` a translation key naming a
    // failure the user must be told about, and `_cancelAckTimer` the bound
    // that stops the whole thing sticking.
    this._cancelPending = false;
    this._cancelWatch = null;
    this._cancelNotice = null;
    this._cancelAckTimer = null;
    this._cancelAckTimeoutMs = CANCEL_ACK_TIMEOUT_MS;
    this._showForm = null;
    this._busy = false;
    this._formError = "";
    this._formValues = { start: "", end: "", soc: "" };
    this.shadowRoot.addEventListener("input", (e) => {
      const input = e.target;
      if (input.id === "form-start") this._formValues.start = input.value;
      else if (input.id === "form-end") this._formValues.end = input.value;
      else if (input.id === "form-soc") this._formValues.soc = input.value;
    });
    this.shadowRoot.addEventListener("click", (e) => {
      const row = e.target.closest(
        ".progress-row.has-tip, .detail-row.has-tip",
      );
      if (row) {
        const key = row.dataset.tipKey;
        if (key) {
          if (this._expandedTips.has(key)) {
            this._expandedTips.delete(key);
            row.classList.remove("expanded");
          } else {
            this._expandedTips.add(key);
            row.classList.add("expanded");
          }
        }
        return;
      }
      const btn = e.target.closest(".action-btn, .form-back");
      if (btn && !btn.disabled) this._handleAction(btn.dataset.action, btn);
    });
  }

  _handleAction(action, btn) {
    if (!this._hass || !action) return;
    // A disconnected frontend cannot deliver a service call at all, so
    // acting on one would leave the user believing they had.  The buttons
    // are rendered disabled in this state; this is the second line of
    // defence for anything that reaches the handler another way.
    if (this._staleState().reason === "connection") return;
    if (action === "cancel") {
      if (!this._cancelConfirm) {
        this._cancelConfirm = true;
        this._render();
        clearTimeout(this._cancelTimer);
        this._cancelTimer = setTimeout(() => {
          this._cancelConfirm = false;
          this._render();
        }, 3000);
        return;
      }
      this._cancelConfirm = false;
      clearTimeout(this._cancelTimer);
      this._startCancel();
      return;
    }
    if (action === "charge" || action === "discharge") {
      this._openForm(action);
      return;
    }
    if (action === "quick") {
      this._quickStart(Number(btn && btn.dataset.hours));
      return;
    }
    if (action === "submit-form") {
      this._submitForm();
      return;
    }
    if (action === "close-form") {
      if (this._busy) return;
      this._showForm = null;
      this._formError = "";
      this._formValues = { start: "", end: "", soc: "" };
      this._render();
    }
  }

  // -- Cancel acknowledgement ------------------------------------------------

  /**
   * A cheap signature of the session the card is currently showing.
   *
   * Used to decide when a pending cancel has been answered: the point is
   * not that the session *ended* specifically, but that HA has sent news of
   * any kind about it.  Continuing to say "cancelling" over a state the
   * card has already re-rendered would be its own small lie.
   */
  _sessionFingerprint() {
    const a = this._attr(this._resolve("operations_entity"));
    return [
      a.charge_active === true,
      a.discharge_active === true,
      a.charge_phase || "",
      a.discharge_phase || "",
    ].join("|");
  }

  /**
   * Fire clear_overrides and acknowledge it on screen.
   *
   * Before this, the confirming click fired the service and re-rendered
   * from unchanged state — so nothing at all changed until HA pushed new
   * state, and the user could not tell a click that had not registered
   * from one that had. `callService` returns a promise, so a real signal is
   * available for both outcomes.
   */
  _startCancel() {
    this._cancelPending = true;
    this._cancelNotice = null;
    this._cancelWatch = this._sessionFingerprint();
    this._render();

    // Bound the acknowledgement.  If the call never settles and no state
    // ever arrives, say so rather than spinning forever.
    clearTimeout(this._cancelAckTimer);
    this._cancelAckTimer = setTimeout(() => {
      this._cancelAckTimer = null;
      if (!this._cancelPending) return;
      this._clearCancelPending("cancel_unconfirmed");
    }, this._cancelAckTimeoutMs);

    let result;
    try {
      result = this._hass.callService("foxess_control", "clear_overrides", {});
    } catch (e) {
      // A synchronous throw is still a failure the user must see.
      console.warn("FoxESS Control: cancel failed", e);
      this._clearCancelPending("cancel_failed");
      return;
    }
    Promise.resolve(result).catch((e) => {
      console.warn("FoxESS Control: cancel rejected", e);
      if (this._cancelPending) this._clearCancelPending("cancel_failed");
    });
  }

  /**
   * Stop acknowledging, optionally leaving a notice, and re-render.
   *
   * When a notice is left behind, `_cancelWatch` is *kept* so the same
   * session-news check that releases a pending cancel also retires the
   * notice.  Otherwise "tap Cancel to retry" would survive the session
   * ending and be read on an idle card that no longer has a Cancel button —
   * advice that cannot be followed, about a session already over.
   */
  _clearCancelPending(noticeKey) {
    this._cancelPending = false;
    clearTimeout(this._cancelAckTimer);
    this._cancelAckTimer = null;
    this._cancelNotice = noticeKey || null;
    if (!noticeKey) this._cancelWatch = null;
    this._render();
  }

  // -- Guided start flow -----------------------------------------------------

  _openForm(mode) {
    const now = new Date();
    const end = new Date(now.getTime() + 2 * 3600 * 1000);
    const endStr = end.getDate() !== now.getDate() ? "23:59" : _hm(end);
    const cfg = this._config || {};
    const socDefault =
      mode === "charge"
        ? (cfg.default_charge_target != null ? cfg.default_charge_target : 100)
        : (cfg.default_discharge_min_soc != null ? cfg.default_discharge_min_soc : 10);
    this._showForm = mode;
    this._formError = "";
    this._formValues = { start: _hm(now), end: endStr, soc: String(socDefault) };
    this._render();
  }

  _readForm() {
    const root = this.shadowRoot;
    const fv = this._formValues;
    return {
      start: (root.getElementById("form-start") || {}).value || fv.start,
      end: (root.getElementById("form-end") || {}).value || fv.end,
      soc: (root.getElementById("form-soc") || {}).value || fv.soc,
    };
  }

  _validateForm(start, end, socRaw) {
    const isCharge = this._showForm === "charge";
    const socMin = isCharge ? 5 : 0;
    const soc = parseInt(socRaw, 10);
    if (!start || !end) return this._t("err_times");
    if (_toMin(end) <= _toMin(start)) return this._t("err_order");
    if (_toMin(end) - _toMin(start) > 240) return this._t("err_max");
    if (!Number.isFinite(soc) || soc < socMin || soc > 100) {
      return this._t("err_soc").replace("{0}", socMin);
    }
    return "";
  }

  _submitForm() {
    if (!this._hass || !this._showForm || this._busy) return;
    const { start, end, soc } = this._readForm();
    const err = this._validateForm(start, end, soc);
    if (err) {
      this._setFormError(err);
      return;
    }
    const socNum = parseInt(soc, 10);
    if (this._showForm === "charge") {
      this._runService("smart_charge", {
        start_time: start,
        end_time: end,
        target_soc: socNum,
      });
    } else {
      this._runService("smart_discharge", {
        start_time: start,
        end_time: end,
        min_soc: socNum,
      });
    }
  }

  _quickStart(hours) {
    if (!this._hass || !this._showForm || this._busy) return;
    if (!Number.isFinite(hours) || hours <= 0) return;
    const service = this._showForm === "charge" ? "force_charge" : "force_discharge";
    this._runService(service, { duration: `${_pad2(hours)}:00:00` });
  }

  async _runService(service, data) {
    if (this._config.replace_conflicts) data.replace_conflicts = true;
    this._setBusy(true);
    this._setFormError("");
    try {
      await this._hass.callService("foxess_control", service, data);
      this._showForm = null;
      this._formValues = { start: "", end: "", soc: "" };
    } catch (err) {
      this._setFormError((err && err.message) || String(err));
    } finally {
      this._setBusy(false);
    }
    this._render();
  }

  _setBusy(busy) {
    this._busy = busy;
    const root = this.shadowRoot;
    root.querySelectorAll(".form-overlay button, .form-overlay input").forEach((el) => {
      if (busy) el.disabled = true;
      else if (el.dataset.tooLate !== "1") el.disabled = false;
    });
  }

  _setFormError(msg) {
    this._formError = msg || "";
    const el = this.shadowRoot.getElementById("form-error");
    if (el) {
      el.textContent = this._formError;
      el.hidden = !this._formError;
    }
  }

  // -- Lovelace lifecycle ----------------------------------------------------

  setConfig(config) {
    // Do NOT bake hardcoded English entity_ids into the stored config.
    // The English defaults are *fallbacks*, applied at render time by
    // _resolve() once the entity_map WS lookup has been consulted.
    // Baking them here would defeat the per-locale entity_id discovery
    // (e.g. `sensor.foxess_intelligente_steuerung` on a DE install).
    // See D-052 / C-020.
    this._config = { ...(config || {}) };
    this._entityMap = null;
    this._fetchPending = false;
  }

  /**
   * Resolve a config key to an entity_id, consulting (in order):
   *   1. an explicit user-set ``this._config[key]``;
   *   2. the ``foxess_control/entity_map`` WS response
   *      (``this._entityMap``);
   *   3. the English default hardcoded below.
   *
   * Step 3 is the graceful-degradation path: it fires only when the
   * WS command fails or the user's integration predates it.  In a
   * healthy DE-locale install, step 2 wins and the real entity_id
   * (e.g. ``sensor.foxess_intelligente_steuerung``) is returned.
   */
  _resolve(key) {
    if (this._config[key]) return this._config[key];
    const roleMap = {
      operations_entity: "smart_operations",
      soc_entity: "battery_soc",
      freshness_entity: "data_freshness",
    };
    const defaults = {
      operations_entity: "sensor.foxess_smart_operations",
      soc_entity: "sensor.foxess_battery_soc",
    };
    const role = roleMap[key];
    if (role && this._entityMap && this._entityMap[role]) {
      return this._entityMap[role];
    }
    return defaults[key] || null;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._entityMap && !this._fetchPending) {
      this._fetchPending = true;
      this._fetchEntityMap();
    }
    this._render();
  }

  async _fetchEntityMap() {
    try {
      this._entityMap = await this._hass.callWS({
        type: "foxess_control/entity_map",
      });
    } catch (_e) {
      this._entityMap = {};
    }
    this._fetchPending = false;
    this._render();
  }

  _getFreshnessEntityId() {
    return this._resolve("freshness_entity");
  }

  getCardSize() {
    return 4;
  }

  static getStubConfig() {
    return {};
  }

  // -- Helpers ---------------------------------------------------------------

  _t(key) {
    const lang = this._hass && (this._hass.language || (this._hass.locale && this._hass.locale.language));
    const strings = _getStrings(lang);
    return strings[key] || TRANSLATIONS.en[key] || key;
  }

  _entity(id) {
    return this._hass && this._hass.states[id];
  }

  _attr(id) {
    const e = this._entity(id);
    return e ? e.attributes : {};
  }

  _state(id) {
    const e = this._entity(id);
    return e ? e.state : null;
  }

  /** Read the data_source attribute from the SoC entity. */
  _getDataSource() {
    const e = this._entity(this._resolve("soc_entity"));
    return e && e.attributes && e.attributes.data_source ? e.attributes.data_source : null;
  }

  _dataSourceBadge(source, ageSeconds) {
    if (!source) return "";
    const labels = { ws: "WS", api: "API", modbus: "Modbus", local: "Local" };
    const label = labels[source] || source;
    // Threshold comes from the shared table, per source.  This used to be a
    // flat 30 s against a 300 s poll interval, so a healthy REST install
    // rendered the stale badge for ~90% of every interval.
    const isStale = _isStaleAge(source, ageSeconds);
    const ageLabel = typeof ageSeconds === "number" ? this._formatAge(ageSeconds) : "";
    const cls = isStale ? "data-source stale" : "data-source";
    const title = ageLabel ? `Data: ${label} (${ageLabel} ago)` : `Data: ${label}`;
    const text = isStale ? `${label} · ${ageLabel}` : label;
    return `<span class="${cls}" title="${title}">${text}</span>`;
  }

  _formatAge(seconds) {
    return _formatAge(seconds);
  }

  /**
   * Whether this card's view is live, and if not, why.
   *
   * `reason` is "connection" (this browser is not receiving updates — every
   * reading is frozen and no service call can be delivered), "data" (the
   * connection is fine but the inverter or cloud API has gone quiet), or
   * null.  The two need opposite responses from the user, so the card must
   * not conflate them.
   */
  _staleState() {
    const dataSource = this._getDataSource();
    const freshnessId = this._getFreshnessEntityId();
    const freshnessEntity = freshnessId && this._entity(freshnessId);
    const lastUpdate =
      freshnessEntity &&
      freshnessEntity.attributes &&
      freshnessEntity.attributes.last_update;
    const age = _ageSeconds(lastUpdate);
    const connected = !this._hass || this._hass.connected !== false;
    return {
      dataSource,
      age,
      connected,
      reason: _staleReason({ connected, dataSource, age }),
    };
  }

  _staleBanner(st) {
    if (!st.reason) return "";
    const ageText = typeof st.age === "number" ? this._formatAge(st.age) : "";
    const message = this._t(
      st.reason === "connection" ? "stale_disconnected" : "stale_data",
    ).replace("{age}", ageText);
    // While disconnected the controls are unavailable, so the banner has to
    // say why — a greyed-out button with no explanation is its own C-020
    // failure.
    const extra =
      st.reason === "connection"
        ? ` <span class="stale-extra">${this._t("stale_controls_disabled")}</span>`
        : "";
    return `<div class="stale-banner"><span class="stale-icon">&#9888;</span>${message}${extra}</div>`;
  }

  _formatPower(watts) {
    if (watts == null) return "";
    const w = Number(watts);
    if (Number.isNaN(w)) return "";
    if (w >= 1000) {
      const kw = w / 1000;
      return kw === Math.floor(kw) ? `${kw} kW` : `${kw.toFixed(1)} kW`;
    }
    return `${w} W`;
  }

  _formatDuration(ms) {
    if (ms <= 0) return this._t("dur_m").replace("{0}", "0");
    const totalMin = Math.round(ms / 60000);
    const h = Math.floor(totalMin / 60);
    const m = totalMin % 60;
    if (h === 0) return this._t("dur_m").replace("{0}", m);
    if (m === 0) return this._t("dur_h").replace("{0}", h);
    return this._t("dur_hm").replace("{0}", h).replace("{1}", m);
  }

  _translateRemaining(text) {
    if (!text) return "";
    // "starts in Xh Ym" / "starts in Xm"
    const startsMatch = text.match(/^starts in (.+)$/);
    if (startsMatch) {
      const dur = this._translateDurationStr(startsMatch[1]);
      return this._t("starts_in").replace("{0}", dur);
    }
    // "defers Xh Ym" / "defers Xm"
    const defersMatch = text.match(/^defers (.+)$/);
    if (defersMatch) {
      const dur = this._translateDurationStr(defersMatch[1]);
      return this._t("defers_in").replace("{0}", dur);
    }
    // "ending"
    if (text === "ending") return this._t("ending");
    // "X.X kWh left"
    const kwhMatch = text.match(/^([\d.]+) kWh left$/);
    if (kwhMatch) return this._t("kwh_left").replace("{0}", kwhMatch[1]);
    // bare duration "Xh Ym" / "Xm" / "Xh"
    return this._translateDurationStr(text);
  }

  _translateDurationStr(text) {
    // "Xh Ym"
    const hm = text.match(/^(\d+)h (\d+)m$/);
    if (hm) return this._t("dur_hm").replace("{0}", hm[1]).replace("{1}", hm[2]);
    // "Xh"
    const ho = text.match(/^(\d+)h$/);
    if (ho) return this._t("dur_h").replace("{0}", ho[1]);
    // "Xm"
    const mo = text.match(/^(\d+)m$/);
    if (mo) return this._t("dur_m").replace("{0}", mo[1]);
    return text;
  }

  // -- Rendering -------------------------------------------------------------

  _render() {
    if (!this._hass) return;

    // Snapshot live DOM form values before any DOM mutation.  The input
    // event listener normally keeps _formValues in sync, but a full
    // re-render (sr.innerHTML = ...) replaces the DOM from _formValues.
    // If any value was set programmatically without an event (e.g.
    // browser autocomplete, Playwright native setter race), the snapshot
    // ensures nothing is lost.
    if (this._showForm) {
      const sr0 = this.shadowRoot;
      const fs = sr0.getElementById("form-start");
      const fe = sr0.getElementById("form-end");
      const fc = sr0.getElementById("form-soc");
      if (fs && fs.value) this._formValues.start = fs.value;
      if (fe && fe.value) this._formValues.end = fe.value;
      if (fc && fc.value) this._formValues.soc = fc.value;
    }

    const st = this._staleState();

    // A cancel is answered by *any* news about the session, so release both
    // the acknowledgement and any failure notice as soon as the fingerprint
    // moves.  This runs before the render below, so the card never paints
    // "cancelling" — or "tap Cancel to retry" — over a session that has
    // already changed underneath it.  The fingerprint deliberately covers
    // only the active flags and phases, so ordinary polling (every 300 s on
    // REST, far more often on WebSocket) leaves a notice up long enough to
    // be read.
    if (
      this._cancelWatch !== null &&
      this._sessionFingerprint() !== this._cancelWatch
    ) {
      this._cancelPending = false;
      this._cancelWatch = null;
      clearTimeout(this._cancelAckTimer);
      this._cancelAckTimer = null;
      this._cancelNotice = null;
    }

    const ops = this._resolve("operations_entity");
    const a = this._attr(ops);
    const soc = a.charge_current_soc ?? a.discharge_current_soc ?? this._getSoc();
    const chargeActive = a.charge_active === true;
    const dischargeActive = a.discharge_active === true;

    const isActive = chargeActive || dischargeActive;

    // A running session supersedes the start form.
    if (isActive && this._showForm && !this._busy) {
      this._showForm = null;
      this._formError = "";
    }
    const formOpen = !!this._showForm && !isActive;

    const headerHtml = this._renderHeader(soc, st);
    const contentHtml = `
      ${chargeActive ? this._renderCharge(a) : ""}
      ${dischargeActive ? this._renderDischarge(a) : ""}
      ${!isActive && !formOpen ? this._renderIdle() : ""}
      ${this._renderProgress(a)}
    `;
    const actionHtml = this._renderActions(isActive, st, formOpen);
    const bannerHtml = this._staleBanner(st);

    const sr = this.shadowRoot;
    const existing = sr.querySelector("ha-card");
    if (formOpen && existing && existing.querySelector(".form-overlay")) {
      // Form already on screen: refresh header/content only so typing
      // and focus are never interrupted by incoming state updates.
      const header = existing.querySelector(".header");
      const content = existing.querySelector(".content");
      if (header) header.outerHTML = headerHtml;
      if (content) content.innerHTML = contentHtml;
      // The partial path must keep the staleness treatment in step too: a
      // card with a form open is exactly when the user is about to act, so
      // it is the worst moment to hide that the view is frozen.
      existing.classList.toggle("stale", st.reason !== null);
      const oldBanner = existing.querySelector(".stale-banner");
      if (bannerHtml) {
        if (oldBanner) oldBanner.outerHTML = bannerHtml;
        else existing.insertAdjacentHTML("afterbegin", bannerHtml);
      } else if (oldBanner) {
        oldBanner.remove();
      }
      return;
    }

    sr.innerHTML = `
      <style>${FoxESSControlCard._styles()}</style>
      <ha-card class="${st.reason ? "stale" : ""}">
        ${bannerHtml}
        ${headerHtml}
        <div class="content">${contentHtml}</div>
        ${formOpen ? this._renderForm() : ""}
        ${actionHtml ? `<div class="action-row">${actionHtml}</div>` : ""}
      </ha-card>
    `;
  }

  /**
   * The action row: Cancel during a session, Charge/Discharge when idle.
   *
   * Disabled only when the frontend is disconnected. Stale *data* leaves
   * every control usable on purpose — the user may well be cancelling
   * *because* they can see something is wrong, the service call still
   * reaches HA, and HA acts on server-side truth rather than on this
   * browser's snapshot. Taking away the one action that fixes the situation
   * would be worse than the staleness that prompted it.
   */
  _renderActions(isActive, st, formOpen = false) {
    const frozen = st.reason === "connection";
    const attrs = frozen
      ? ` disabled title="${this._t("stale_controls_disabled")}"`
      : "";
    const notice = this._cancelNotice
      ? `<div class="action-notice">${this._t(this._cancelNotice)}</div>`
      : "";
    if (!isActive) {
      // While the start form is open it owns the actions (Back / Start /
      // Cancel), so the idle Charge/Discharge pair is not repeated below it.
      if (formOpen) return notice;
      return `${notice}
         <button class="action-btn" data-action="charge"${attrs}>${this._t("btn_charge")}</button>
         <button class="action-btn" data-action="discharge"${attrs}>${this._t("btn_discharge")}</button>`;
    }
    if (this._config.show_cancel === false) return notice;
    // An in-flight cancel is disabled regardless of connection state, so a
    // second click cannot fire a second clear_overrides.
    const pending = this._cancelPending;
    const label = pending
      ? this._t("btn_cancelling")
      : this._cancelConfirm
        ? this._t("btn_confirm_cancel")
        : this._t("btn_cancel");
    const cls =
      "action-btn cancel" +
      (this._cancelConfirm && !pending ? " confirming" : "") +
      (pending ? " pending" : "");
    const disabled = pending ? " disabled" : attrs;
    return `${notice}
        <button class="${cls}" data-action="cancel"${disabled}>
               ${label}
             </button>`;
  }

  _renderForm() {
    const mode = this._showForm;
    const isCharge = mode === "charge";
    const socLabel = isCharge ? this._t("target") : this._t("min_soc");
    const fv = this._formValues;
    const socDefault = fv.soc !== "" && fv.soc != null ? fv.soc : (isCharge ? 100 : 10);
    const socMin = isCharge ? 5 : 0;

    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    const cfgDur = this._config.quick_durations;
    const durations = Array.isArray(cfgDur) && cfgDur.length ? cfgDur : [1, 2];
    const quick = durations
      .map((h) => {
        const late = nowMin + h * 60 >= 1440;
        const label = h === 1 ? this._t("hour_one") : this._t("hours_n").replace("{0}", h);
        const extra = late
          ? ` disabled data-too-late="1" title="${_esc(this._t("past_midnight"))}"`
          : "";
        return `<button class="action-btn quick" data-action="quick" data-hours="${h}"${extra}>${_esc(label)}</button>`;
      })
      .join("");

    return `
      <div class="form-overlay" data-mode="${mode}">
        <div class="form-head">
          <button class="form-back" data-action="close-form" aria-label="${_esc(this._t("btn_back"))}">&#8592;</button>
          <span class="form-title">${isCharge ? this._t("btn_charge") : this._t("btn_discharge")}</span>
        </div>

        <div class="form-group">
          <div class="form-group-title">${this._t("start_now")}</div>
          <div class="quick-row">${quick}</div>
          <div class="form-hint">${this._t("quick_hint")}</div>
        </div>

        <div class="form-group">
          <div class="form-group-title">${this._t("or_schedule")}</div>
          <div class="form-row">
            <label for="form-start">${this._t("label_start")}</label>
            <input type="time" id="form-start" value="${_esc(fv.start)}">
          </div>
          <div class="form-row">
            <label for="form-end">${this._t("label_end")}</label>
            <input type="time" id="form-end" value="${_esc(fv.end)}">
          </div>
          <div class="form-row">
            <label for="form-soc">${socLabel} (%)</label>
            <input type="number" id="form-soc" inputmode="numeric" min="${socMin}" max="100" value="${_esc(socDefault)}">
          </div>
        </div>

        <div class="form-error" id="form-error" role="alert"${this._formError ? "" : " hidden"}>${_esc(this._formError)}</div>

        <div class="form-buttons">
          <button class="action-btn primary" data-action="submit-form">${this._t("btn_start")}</button>
          <button class="action-btn" data-action="close-form">${this._t("btn_cancel")}</button>
        </div>
      </div>
    `;
  }

  _getSoc() {
    const s = this._state(this._resolve("soc_entity"));
    return s != null && s !== "unavailable" && s !== "unknown"
      ? parseFloat(s)
      : null;
  }

  _renderHeader(soc, staleState) {
    const socVal = soc != null ? Math.round(soc) : null;
    const socPct = socVal != null ? Math.max(0, Math.min(100, socVal)) : 0;

    // Battery bar colour
    let barColor = "var(--success-color, #4caf50)";
    if (socPct <= 15) barColor = "var(--error-color, #f44336)";
    else if (socPct <= 30) barColor = "var(--warning-color, #ff9800)";

    const st = staleState || this._staleState();

    return `
      <div class="header">
        <div class="header-left">
          <div class="title">${this._t("title")}${this._dataSourceBadge(st.dataSource, st.age)}</div>
        </div>
        <div class="header-right">
          <div class="soc-group">
            <svg class="battery-icon" viewBox="0 0 24 14" width="32" height="18">
              <rect x="0.5" y="0.5" width="20" height="13" rx="2" ry="2"
                    fill="none" stroke="var(--primary-text-color)" stroke-width="1"/>
              <rect x="20.5" y="4" width="3" height="6" rx="1" ry="1"
                    fill="var(--primary-text-color)"/>
              <rect x="2" y="2" width="${(socPct / 100) * 17}" height="10" rx="1" ry="1"
                    fill="${barColor}"/>
            </svg>
            <span class="soc-text">${socVal != null ? socVal + "%" : "—"}</span>
          </div>
        </div>
      </div>
    `;
  }

  _renderCharge(a) {
    const phase = a.charge_phase;
    const scheduled = phase === "scheduled";
    const deferred = phase === "deferred";
    // Treat anything that isn't actively charging as "not charging" for
    // the power-row suppression below.  Scheduled (pre-window) and
    // deferred (window open, waiting) both hide the power row.
    const notCharging = scheduled || deferred;
    const power = a.charge_power_w || 0;
    const target = a.charge_target_soc;
    const current = a.charge_current_soc;
    const startSoc = a.charge_start_soc;
    const remaining = a.charge_remaining || "";
    const window = a.charge_window || "";
    const slackS = a.charge_time_slack_s;
    // Match the progress-bar's SoC precision: show two decimals once the
    // interpolated value has drifted from the last confirmed integer, so
    // the deferred-phase target row tracks the same number the progress
    // bar would show during active charging.
    const socChanged =
      current != null && startSoc != null &&
      Math.round(current) !== Math.round(startSoc);
    const curStr = current != null
      ? (socChanged ? current.toFixed(2) : String(Math.round(current))) + "%"
      : "?%";
    const title = scheduled
      ? this._t("charge_scheduled")
      : deferred
      ? this._t("charge_deferred")
      : this._t("smart_charge");

    return `
      <div class="section charge">
        <div class="section-header">
          <div class="section-icon-group">
            <span class="dot ${notCharging ? "dot-waiting" : "dot-active"}"></span>
            <span class="section-title">${title}</span>
          </div>
          <span class="section-badge charge-badge">${this._translateRemaining(remaining)}</span>
        </div>
        <div class="section-body">
          <div class="detail-row">
            <span class="detail-label">${this._t("window")}</span>
            <span class="detail-value">${window}</span>
          </div>
          ${Number.isFinite(slackS) && slackS > 0 ? `
          <div class="detail-row">
            <span class="detail-label">${this._t("slack")}</span>
            <span class="detail-value">${this._formatDuration(slackS * 1000)}</span>
          </div>` : ""}
          ${!notCharging ? `
          <div class="detail-row">
            <span class="detail-label">${this._t("power")}</span>
            <span class="detail-value">${this._formatPower(power)}</span>
          </div>` : ""}
          <div class="detail-row">
            <span class="detail-label">${this._t("target")}</span>
            <span class="detail-value">${curStr} → ${target != null ? target : "?"}%</span>
          </div>
          ${a.charge_deferred_reason ? `
          <div class="detail-row detail-row-wide">
            <span class="detail-label">${this._t("deferred_reason")}</span>
            <span class="detail-value detail-value-wrap">${a.charge_deferred_reason}</span>
          </div>` : ""}
        </div>
      </div>
    `;
  }

  _renderDischarge(a) {
    const power = a.discharge_power_w || 0;
    const minSoc = a.discharge_min_soc;
    const current = a.discharge_current_soc;
    const remaining = a.discharge_remaining || "";
    const window = a.discharge_window || "";
    const slackS = a.discharge_time_slack_s;
    const beforeStart = remaining.startsWith && remaining.startsWith("starts");
    const scheduled = beforeStart || remaining.startsWith("scheduled");
    const opsState = this._state(this._resolve("operations_entity")) || "";
    const suspended = opsState.includes("suspended");
    const deferred = opsState.includes("deferred");

    // Feed-in energy progress
    const feedinLimit = a.discharge_feedin_limit_kwh;
    const feedinUsed = a.discharge_feedin_used_kwh;
    const feedinProjected = a.discharge_feedin_projected_kwh;

    return `
      <div class="section discharge">
        <div class="section-header">
          <div class="section-icon-group">
            <span class="dot ${scheduled || suspended || deferred ? "dot-waiting" : "dot-active dot-discharge"}"></span>
            <span class="section-title">${scheduled ? this._t("discharge_scheduled") : deferred ? this._t("discharge_deferred") : suspended ? this._t("discharge_suspended") : this._t("smart_discharge")}</span>
          </div>
          <span class="section-badge discharge-badge">${this._translateRemaining(remaining)}</span>
        </div>
        <div class="section-body">
          <div class="detail-row">
            <span class="detail-label">${this._t("window")}</span>
            <span class="detail-value">${window}</span>
          </div>
          ${Number.isFinite(slackS) && slackS > 0 ? `
          <div class="detail-row">
            <span class="detail-label">${this._t("slack")}</span>
            <span class="detail-value">${this._formatDuration(slackS * 1000)}</span>
          </div>` : ""}
          <div class="detail-row">
            <span class="detail-label">${this._t("power")}</span>
            <span class="detail-value">${this._renderDischargePowerValue(a, power, deferred, scheduled)}</span>
          </div>
          ${a.discharge_safety_floor_w > 0 ? this._renderSafetyFloorRow(a) : ""}
          <div class="detail-row">
            <span class="detail-label">${this._t("min_soc")}</span>
            <span class="detail-value">${minSoc != null ? minSoc + "%" : "—"}</span>
          </div>
          ${a.discharge_deferred_reason ? `
          <div class="detail-row detail-row-wide">
            <span class="detail-label">${this._t("deferred_reason")}</span>
            <span class="detail-value detail-value-wrap">${a.discharge_deferred_reason}</span>
          </div>` : ""}
          ${feedinLimit != null ? `
          <div class="detail-row">
            <span class="detail-label">${this._t("feedin")}</span>
            <span class="detail-value">${feedinUsed != null ? feedinUsed : "—"} / ${feedinLimit} kWh${feedinProjected != null ? ` (→${feedinProjected})` : ""}</span>
          </div>` : ""}
        </div>
      </div>
    `;
  }

  _renderDischargePowerValue(a, power, deferred, scheduled) {
    if (deferred) return this._t("self_use");
    if (scheduled) return "—";
    const inv = this._formatPower(power);
    const tgt = a.discharge_target_power_w != null && a.discharge_target_power_w !== power
      ? ` <span style="opacity:0.5">→ ${this._formatPower(a.discharge_target_power_w)}</span>`
      : "";
    if (a.discharge_grid_export_limit_w) {
      const expStr = this._formatPower(a.discharge_grid_export_limit_w);
      const clampClass = a.discharge_clamp_active ? "clamp-active" : "";
      const icon = a.discharge_clamp_active
        ? `<ha-icon icon="mdi:fence" title="${this._t("clamp_active_tooltip")}" class="clamp-icon"></ha-icon>`
        : "";
      return `<span class="inverter-power">${inv}</span>${tgt}<span class="clamp-sep"> / </span><span class="export-power ${clampClass}">${expStr}${icon}</span>`;
    }
    return `${inv}${tgt}`;
  }

  _renderSafetyFloorRow(a) {
    // UX: the label "safety floor" is unintuitive — a user seeing
    // "Safety floor: 3.5 kW" has no way to know this is the *minimum*
    // discharge power the algorithm will use, nor where the number
    // came from.  Click-to-expand explainer (same pattern as progress
    // bars) reveals the peak × 1.5 formula and the rationale.
    const expanded = this._expandedTips.has("safety_floor");
    const clamping =
      a.discharge_paced_target_w != null &&
      a.discharge_paced_target_w < a.discharge_safety_floor_w;
    const arrow = clamping
      ? `<ha-icon icon="mdi:arrow-up-bold" title="${this._t("floor_clamping_tooltip")}" class="floor-active-hint"></ha-icon>`
      : "";
    const peakKw = a.discharge_peak_consumption_kw;
    const peakStr =
      typeof peakKw === "number" && peakKw > 0
        ? this._formatPower(peakKw * 1000)
        : "?";
    const explainer = this._t("safety_floor_explainer").replace(
      "{peak}",
      peakStr,
    );
    return `
      <div class="detail-row has-tip${expanded ? " expanded" : ""}"
           data-tip-key="safety_floor">
        <div class="detail-row-main">
          <span class="detail-label">${this._t("safety_floor")}</span>
          <span class="detail-value">
            ${this._formatPower(a.discharge_safety_floor_w)}
            ${arrow}
            <ha-icon icon="mdi:information-outline" class="tip-indicator"></ha-icon>
          </span>
        </div>
        <div class="detail-tip">${explainer}</div>
      </div>
    `;
  }

  _renderIdle() {
    return `
      <div class="idle">
        <svg class="idle-icon" viewBox="0 0 24 24" width="40" height="40">
          <path fill="var(--secondary-text-color)"
                d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48
                   10-10S17.52 2 12 2zm-2 15l-5-5 1.41-1.41L10
                   14.17l7.59-7.59L19 8l-9 9z"/>
        </svg>
        <div class="idle-text">${this._t("no_active")}</div>
      </div>
    `;
  }

  _progressBar(label, value, pct, fillClass, tooltip, tipKey) {
    const hasTip = !!tooltip;
    const expanded = hasTip && tipKey && this._expandedTips.has(tipKey);
    return `
      <div class="progress-row${hasTip ? " has-tip" : ""}${expanded ? " expanded" : ""}"${tipKey ? ` data-tip-key="${tipKey}"` : ""}>
        <div class="detail-row">
          <span class="detail-label">${label}</span>
          <span class="detail-value">${value}</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill ${fillClass}" style="width:${pct}%"></div>
        </div>
        ${hasTip ? `<div class="progress-tip">${tooltip}</div>` : ""}
      </div>
    `;
  }

  _timeProgressBar(label, value, pct, horizonPct, tooltip, tipKey) {
    const hasTip = !!tooltip;
    const expanded = hasTip && tipKey && this._expandedTips.has(tipKey);
    const marker = horizonPct != null
      ? `<div class="horizon-marker" style="left:${horizonPct}%" title="Schedule horizon"></div>`
      : "";
    return `
      <div class="progress-row${hasTip ? " has-tip" : ""}${expanded ? " expanded" : ""}"${tipKey ? ` data-tip-key="${tipKey}"` : ""}>
        <div class="detail-row">
          <span class="detail-label">${label}</span>
          <span class="detail-value">${value}</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill time-fill" style="width:${pct}%"></div>${marker}
        </div>
        ${hasTip ? `<div class="progress-tip">${tooltip}</div>` : ""}
      </div>
    `;
  }

  _socProgressBar(label, value, confirmedPct, projectedPct, fillClass, tooltip, tipKey) {
    // Two-zone SoC bar: solid confirmed + semi-transparent projected.
    // When only integer SoC is available, both are equal (no projected zone).
    const hasTip = !!tooltip;
    const expanded = hasTip && tipKey && this._expandedTips.has(tipKey);
    const projectedWidth = Math.max(0, projectedPct - confirmedPct);
    return `
      <div class="progress-row${hasTip ? " has-tip" : ""}${expanded ? " expanded" : ""}"${tipKey ? ` data-tip-key="${tipKey}"` : ""}>
        <div class="detail-row">
          <span class="detail-label">${label}</span>
          <span class="detail-value">${value}</span>
        </div>
        <div class="progress-track">
          <div class="progress-fill ${fillClass}" style="width:${confirmedPct}%"></div>${projectedWidth > 0.2 ? `<div class="progress-fill ${fillClass} projected" style="width:${projectedWidth}%"></div>` : ""}
        </div>
        ${hasTip ? `<div class="progress-tip">${tooltip}</div>` : ""}
      </div>
    `;
  }

  _energyScheduleBar(label, value, actualPct, expectedPct, tooltip, tipKey) {
    // Show energy progress with a coloured gap segment indicating
    // whether discharge is ahead of or behind the ideal schedule.
    const lo = Math.min(actualPct, expectedPct);
    const hi = Math.max(actualPct, expectedPct);
    const gapWidth = hi - lo;
    const ahead = actualPct >= expectedPct;
    const gapClass = ahead ? "energy-ahead" : "energy-behind";
    const hasTip = !!tooltip;
    const expanded = hasTip && tipKey && this._expandedTips.has(tipKey);

    return `
      <div class="progress-row${hasTip ? " has-tip" : ""}${expanded ? " expanded" : ""}"${tipKey ? ` data-tip-key="${tipKey}"` : ""}>
        <div class="detail-row">
          <span class="detail-label">${label}</span>
          <span class="detail-value">${value}</span>
        </div>
        <div class="progress-track">
          <div class="energy-fill" style="width:${lo}%"></div>${gapWidth > 0.5 ? `<div class="${gapClass}" style="width:${gapWidth}%"></div>` : ""}
        </div>
        ${hasTip ? `<div class="progress-tip">${tooltip}</div>` : ""}
      </div>
    `;
  }

  _timeProgress(startIso, endIso, now) {
    const startTime = startIso ? new Date(startIso).getTime() : null;
    const endTime = endIso ? new Date(endIso).getTime() : null;
    if (!startTime || !endTime || endTime <= startTime) return { pct: 0, label: "", remaining: 0 };
    const elapsed = now - startTime;
    const total = endTime - startTime;
    return {
      pct: Math.min(100, Math.max(0, (elapsed / total) * 100)),
      label: `${this._formatDuration(elapsed)} / ${this._formatDuration(total)}`,
      remaining: Math.max(0, total - elapsed),
    };
  }

  _renderProgress(a) {
    const chargeActive = a.charge_active === true;
    const dischargeActive = a.discharge_active === true;
    if (!chargeActive && !dischargeActive) return "";

    const now = Date.now();
    let bars = "";

    if (chargeActive && a.charge_phase !== "deferred" && a.charge_phase !== "scheduled") {
      const startSoc = a.charge_start_soc;
      const current = a.charge_current_soc;
      const confirmed = a.charge_confirmed_soc ?? current;
      const target = a.charge_target_soc;

      let socPct = 0;
      let confirmedPct = 0;
      if (startSoc != null && target != null && current != null && target > startSoc) {
        socPct = Math.min(100, Math.max(0, ((current - startSoc) / (target - startSoc)) * 100));
        confirmedPct = Math.min(100, Math.max(0, ((confirmed - startSoc) / (target - startSoc)) * 100));
      }
      const socChanged = confirmed != null && startSoc != null && Math.round(confirmed) !== Math.round(startSoc);
      const curStr = current != null ? (socChanged ? current.toFixed(2) : Math.round(current)) + "%" : "?%";
      const tgtStr = target != null ? target + "%" : "?%";
      const socLabel = startSoc != null && Math.round(startSoc) !== Math.round(current ?? startSoc)
        ? `${Math.round(startSoc)}% → ${curStr} → ${tgtStr}`
        : `${curStr} → ${tgtStr}`;
      const time = this._timeProgress(a.charge_start_time, a.charge_end_time, now);

      const socTip = current != null && target != null
        ? this._t("tip_soc_charge").replace("{0}", socChanged ? current.toFixed(2) : String(Math.round(current))).replace("{1}", target).replace("{2}", Math.max(0, target - current).toFixed(1))
        : "";
      const timeTip = time.label
        ? this._t("tip_time").replace("{0}", this._formatDuration(now - new Date(a.charge_start_time).getTime())).replace("{1}", this._formatDuration(new Date(a.charge_end_time).getTime() - new Date(a.charge_start_time).getTime())).replace("{2}", this._formatDuration(time.remaining))
        : "";

      const chargePower = a.charge_power_w || 0;
      const chargeMax = a.charge_max_power_w || 1;
      const chargePowerPct = Math.min(100, Math.max(0, (chargePower / chargeMax) * 100));
      const chargePhase = a.charge_phase;
      const chargePowerTip = chargePhase === "deferred"
        ? this._t("tip_power_charge_deferred")
        : this._t("tip_power_active").replace("{0}", this._formatPower(chargePower)).replace("{1}", this._formatPower(chargeMax));

      bars += this._socProgressBar(this._t("soc"), socLabel, confirmedPct, socPct, "charge-fill", socTip, "charge-soc");
      bars += this._progressBar(this._t("power"), this._formatPower(chargePower), chargePowerPct, "charge-fill", chargePowerTip, "charge-power");
      bars += this._progressBar(this._t("time"), time.label, time.pct, "time-fill", timeTip, "charge-time");
    }

    if (dischargeActive && a.discharge_phase !== "scheduled") {
      const startSoc = a.discharge_start_soc;
      const current = a.discharge_current_soc;
      const confirmed = a.discharge_confirmed_soc ?? current;
      const minSoc = a.discharge_min_soc;

      let socPct = 0;
      let confirmedPct = 0;
      if (startSoc != null && minSoc != null && current != null && startSoc > minSoc) {
        socPct = Math.min(100, Math.max(0, ((startSoc - current) / (startSoc - minSoc)) * 100));
        confirmedPct = Math.min(100, Math.max(0, ((startSoc - confirmed) / (startSoc - minSoc)) * 100));
      }
      const socChanged = confirmed != null && startSoc != null && Math.round(confirmed) !== Math.round(startSoc);
      const curStr = current != null ? (socChanged ? current.toFixed(2) : Math.round(current)) + "%" : "?%";
      const minStr = minSoc != null ? minSoc + "%" : "?%";
      const socLabel = startSoc != null && Math.round(startSoc) !== Math.round(current ?? startSoc)
        ? `${Math.round(startSoc)}% → ${curStr} → ${minStr}`
        : `${curStr} → ${minStr}`;

      const socTip = current != null && minSoc != null
        ? this._t("tip_soc_discharge").replace("{0}", socChanged ? current.toFixed(2) : String(Math.round(current))).replace("{1}", minSoc).replace("{2}", Math.max(0, current - minSoc).toFixed(1))
        : "";
      bars += this._socProgressBar(this._t("soc"), socLabel, confirmedPct, socPct, "discharge-fill", socTip, "discharge-soc");

      const dischPower = a.discharge_power_w || 0;
      const dischMax = a.discharge_max_power_w || 1;
      const dischPowerPct = Math.min(100, Math.max(0, (dischPower / dischMax) * 100));
      const dischPhase = a.discharge_phase;
      let dischPowerTip;
      if (dischPhase === "deferred") {
        dischPowerTip = this._t("tip_power_deferred");
      } else if (dischPhase === "suspended") {
        dischPowerTip = this._t("tip_power_suspended");
      } else {
        dischPowerTip = this._t("tip_power_active").replace("{0}", this._formatPower(dischPower)).replace("{1}", this._formatPower(dischMax));
      }
      const dischPowerLabel = dischPhase === "deferred" ? this._t("self_use") : this._formatPower(dischPower);
      bars += this._progressBar(this._t("power"), dischPowerLabel, dischPowerPct, "discharge-fill", dischPowerTip, "discharge-power");

      const time = this._timeProgress(a.discharge_start_time, a.discharge_end_time, now);

      const feedinLimit = a.discharge_feedin_limit_kwh;
      if (feedinLimit != null && feedinLimit > 0) {
        const used = a.discharge_feedin_used_kwh ?? 0;
        const energyPct = Math.min(100, Math.max(0, (used / feedinLimit) * 100));
        const remaining = Math.max(0, feedinLimit - used).toFixed(1);
        let energyTip = this._t("tip_energy").replace("{0}", used.toFixed(1)).replace("{1}", feedinLimit.toFixed(1)).replace("{2}", remaining);
        const diff = Math.abs(energyPct - time.pct) * feedinLimit / 100;
        if (diff > 0.05) {
          energyTip += " · " + (energyPct >= time.pct
            ? this._t("tip_energy_ahead").replace("{0}", diff.toFixed(1))
            : this._t("tip_energy_behind").replace("{0}", diff.toFixed(1)));
        }
        bars += this._energyScheduleBar(this._t("energy"), `${used} / ${feedinLimit} kWh`, energyPct, time.pct, energyTip, "discharge-energy");
      }

      const timeTip = time.label
        ? this._t("tip_time").replace("{0}", this._formatDuration(now - new Date(a.discharge_start_time).getTime())).replace("{1}", this._formatDuration(new Date(a.discharge_end_time).getTime() - new Date(a.discharge_start_time).getTime())).replace("{2}", this._formatDuration(time.remaining))
        : "";

      // Schedule horizon marker — shows how far ahead the inverter
      // schedule extends.  If HA goes down, the schedule expires at
      // this point and the inverter reverts to self-use.
      const horizon = a.discharge_schedule_horizon;
      let horizonPct = null;
      if (horizon) {
        const hTime = new Date(horizon).getTime();
        const startTime = new Date(a.discharge_start_time).getTime();
        const endTime = new Date(a.discharge_end_time).getTime();
        const total = endTime - startTime;
        if (total > 0) {
          horizonPct = Math.min(100, Math.max(0, ((hTime - startTime) / total) * 100));
        }
      }
      bars += this._timeProgressBar(this._t("time"), time.label, time.pct, horizonPct, timeTip, "discharge-time");
    }

    if (!bars) return "";
    return `
      <div class="progress-section">
        <div class="progress-label">${this._t("progress")}</div>
        ${bars}
      </div>
    `;
  }

  // -- Styles ----------------------------------------------------------------

  static _styles() {
    return `
      :host {
        --fc-charge: #4caf50;
        --fc-charge-bg: rgba(76, 175, 80, 0.08);
        --fc-discharge: #ff9800;
        --fc-discharge-bg: rgba(255, 152, 0, 0.08);
        --fc-energy: #2196f3;
        --fc-radius: 12px;
        --fc-section-radius: 10px;
      }

      ha-card {
        overflow: hidden;
      }

      /* Header */
      .header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 16px 20px 12px;
      }
      .title {
        font-size: 16px;
        font-weight: 600;
        color: var(--primary-text-color);
        letter-spacing: -0.01em;
      }
      .data-source {
        font-size: 9px;
        font-weight: 600;
        padding: 1px 5px;
        border-radius: 4px;
        background: var(--secondary-background-color, rgba(0,0,0,0.06));
        color: var(--secondary-text-color);
        margin-left: 6px;
        vertical-align: middle;
        letter-spacing: 0.03em;
      }
      .data-source.stale {
        background: rgba(var(--rgb-warning-color, 255, 152, 0), 0.15);
        color: var(--primary-text-color);
      }

      /* Stale treatment.  Banner and CSS both come from foxess-stale.js so
         this card and the overview card look and behave alike.  The banner
         stays at full strength while the readings behind it are dimmed and
         desaturated — the banner is the one thing on a stale card that *is*
         current. */
      ${_STALE_BANNER_CSS}
      .stale-extra {
        font-weight: 500;
        opacity: 0.85;
      }
      ${_staleDimCss("ha-card.stale .header, ha-card.stale .content, ha-card.stale .form-overlay")}

      .header-right {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .soc-group {
        display: flex;
        align-items: center;
        gap: 6px;
      }
      .soc-text {
        font-size: 18px;
        font-weight: 700;
        color: var(--primary-text-color);
      }

      /* Content */
      .content {
        padding: 0 16px 16px;
      }
      .content:empty {
        padding: 0;
      }

      /* Sections (charge / discharge) */
      .section {
        border-radius: var(--fc-section-radius);
        padding: 14px 16px;
        margin-bottom: 10px;
      }
      .section:last-child {
        margin-bottom: 0;
      }
      .charge {
        background: var(--fc-charge-bg);
        border: 1px solid rgba(76, 175, 80, 0.18);
      }
      .discharge {
        background: var(--fc-discharge-bg);
        border: 1px solid rgba(255, 152, 0, 0.18);
      }

      .section-header {
        display: flex;
        justify-content: space-between;
        align-items: center;
        margin-bottom: 10px;
      }
      .section-icon-group {
        display: flex;
        align-items: center;
        gap: 8px;
      }
      .section-title {
        font-size: 14px;
        font-weight: 600;
        color: var(--primary-text-color);
      }

      /* Pulsing status dot */
      .dot {
        width: 8px;
        height: 8px;
        border-radius: 50%;
        flex-shrink: 0;
      }
      .dot-active {
        background: var(--fc-charge);
        box-shadow: 0 0 0 0 rgba(76, 175, 80, 0.5);
        animation: pulse 2s ease-in-out infinite;
      }
      .dot-active.dot-discharge {
        background: var(--fc-discharge);
        box-shadow: 0 0 0 0 rgba(255, 152, 0, 0.5);
        animation: pulse-discharge 2s ease-in-out infinite;
      }
      .dot-waiting {
        background: var(--secondary-text-color);
        opacity: 0.5;
      }

      @keyframes pulse {
        0%, 100% { box-shadow: 0 0 0 0 rgba(76, 175, 80, 0.4); }
        50% { box-shadow: 0 0 0 6px rgba(76, 175, 80, 0); }
      }
      @keyframes pulse-discharge {
        0%, 100% { box-shadow: 0 0 0 0 rgba(255, 152, 0, 0.4); }
        50% { box-shadow: 0 0 0 6px rgba(255, 152, 0, 0); }
      }
      @media (prefers-reduced-motion: reduce) {
        .dot-active, .dot-active.dot-discharge { animation: none; }
      }

      /* Badge (remaining time) */
      .section-badge {
        font-size: 12px;
        font-weight: 600;
        padding: 3px 10px;
        border-radius: 20px;
        white-space: nowrap;
      }
      .charge-badge {
        background: rgba(76, 175, 80, 0.15);
        color: var(--fc-charge);
      }
      .discharge-badge {
        background: rgba(255, 152, 0, 0.15);
        color: var(--fc-discharge);
      }

      /* Detail rows */
      .section-body {
        display: flex;
        flex-direction: column;
        gap: 4px;
      }
      .detail-row {
        display: flex;
        justify-content: space-between;
        align-items: center;
        font-size: 13px;
      }
      .detail-label {
        color: var(--secondary-text-color);
      }
      .detail-value {
        color: var(--primary-text-color);
        font-weight: 500;
      }
      .inverter-power { /* default detail-value styling */ }
      .clamp-sep { opacity: 0.4; padding: 0 0.2em; }
      .export-power { opacity: 0.6; font-size: 0.95em; }
      .export-power.clamp-active { opacity: 1; color: var(--warning-color, #f0b400); }
      .clamp-icon { --mdc-icon-size: 14px; margin-left: 2px; }
      .floor-active-hint {
        --mdc-icon-size: 14px;
        color: var(--warning-color, #f0b400);
        margin-left: 4px;
      }
      .detail-row-wide { flex-direction: column; align-items: flex-start; }
      .detail-value-wrap {
        white-space: normal;
        word-wrap: break-word;
        opacity: 0.85;
        font-size: 0.92em;
        margin-top: 2px;
      }
      /* Expandable detail row — same affordance as .progress-row.has-tip. */
      .detail-row.has-tip {
        flex-direction: column;
        align-items: stretch;
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
      }
      .detail-row.has-tip .detail-row-main {
        display: flex;
        justify-content: space-between;
        align-items: center;
      }
      .detail-row.has-tip .tip-indicator {
        --mdc-icon-size: 14px;
        opacity: 0.5;
        margin-left: 4px;
      }
      .detail-row.has-tip .detail-tip {
        max-height: 0;
        overflow: hidden;
        font-size: 0.78em;
        color: var(--secondary-text-color, #888);
        line-height: 1.4;
        transition: max-height 0.25s ease, margin-top 0.25s ease, opacity 0.2s ease;
        opacity: 0;
      }
      .detail-row.has-tip.expanded .detail-tip {
        max-height: 6em;
        margin-top: 4px;
        opacity: 1;
      }

      /* Progress bars */
      .progress-section {
        margin-top: 12px;
        padding-top: 10px;
        border-top: 1px solid var(--divider-color, rgba(0, 0, 0, 0.08));
      }
      .progress-label {
        font-size: 11px;
        font-weight: 600;
        color: var(--secondary-text-color);
        text-transform: uppercase;
        letter-spacing: 0.05em;
        margin-bottom: 8px;
      }
      .progress-row {
        margin-bottom: 8px;
      }
      .progress-row:last-child {
        margin-bottom: 0;
      }
      .progress-row.has-tip {
        cursor: pointer;
        -webkit-tap-highlight-color: transparent;
      }
      .progress-tip {
        max-height: 0;
        overflow: hidden;
        font-size: 0.78em;
        color: var(--secondary-text-color, #888);
        line-height: 1.4;
        transition: max-height 0.2s ease, margin-top 0.2s ease, opacity 0.2s ease;
        opacity: 0;
      }
      .progress-row.expanded .progress-tip {
        max-height: 3em;
        margin-top: 4px;
        opacity: 1;
      }
      .progress-track {
        position: relative;
        display: flex;
        height: 6px;
        background: var(--secondary-background-color, rgba(0, 0, 0, 0.08));
        border-radius: 3px;
        overflow: hidden;
        margin-top: 4px;
      }
      .progress-fill {
        height: 100%;
        transition: width 0.6s ease;
      }
      .charge-fill {
        background: linear-gradient(90deg, var(--fc-charge), #81c784);
      }
      .discharge-fill {
        background: linear-gradient(90deg, var(--fc-discharge), #ffb74d);
      }
      .progress-fill.projected {
        opacity: 0.35;
      }
      .horizon-marker {
        position: absolute;
        top: 0;
        bottom: 0;
        width: 2px;
        background: var(--primary-text-color, #333);
        opacity: 0.5;
        border-radius: 1px;
        z-index: 1;
      }
      .energy-fill {
        background: linear-gradient(90deg, var(--fc-energy), #64b5f6);
      }
      .energy-ahead {
        height: 100%;
        background: rgba(76, 175, 80, 0.55);
        transition: width 0.6s ease;
      }
      .energy-behind {
        height: 100%;
        background: rgba(244, 67, 54, 0.55);
        transition: width 0.6s ease;
      }
      .time-fill {
        background: linear-gradient(90deg, var(--primary-text-color, #666), var(--secondary-text-color, #999));
        opacity: 0.3;
      }

      /* Idle state */
      .idle {
        text-align: center;
        padding: 24px 16px 12px;
      }
      .idle-icon {
        opacity: 0.3;
        margin-bottom: 8px;
      }
      .idle-text {
        font-size: 15px;
        font-weight: 500;
        color: var(--primary-text-color);
        opacity: 0.7;
      }

      /* Action buttons */
      .action-row {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
        padding: 8px 16px 12px;
      }
      /* Cancel feedback: takes a full row above the buttons so it reads as a
         statement about the last action rather than a label on a control. */
      .action-notice {
        flex: 1 1 100%;
        font-size: 12px;
        line-height: 1.35;
        font-weight: 500;
        color: var(--error-color, #f44336);
      }
      .action-btn {
        flex: 1;
        min-height: 44px;
        padding: 8px 12px;
        border: 1px solid var(--divider-color, #e0e0e0);
        border-radius: 8px;
        background: var(--card-background-color, #fff);
        color: var(--primary-text-color);
        font-size: 14px;
        font-weight: 500;
        cursor: pointer;
        transition: background 0.2s, border-color 0.2s;
      }
      .action-btn:hover {
        background: var(--secondary-background-color, #f5f5f5);
      }
      .action-btn:focus-visible,
      .form-back:focus-visible,
      .form-row input:focus-visible {
        outline: 2px solid var(--primary-color);
        outline-offset: 2px;
      }
      .action-btn:disabled,
      .form-back:disabled {
        opacity: 0.45;
        cursor: default;
      }
      .action-btn.cancel {
        border-color: var(--error-color, #f44336);
        color: var(--error-color, #f44336);
      }
      .action-btn.confirming {
        background: var(--error-color, #f44336);
        color: #fff;
        border-color: var(--error-color, #f44336);
      }
      /* Unavailable: either disconnected, or a cancel already in flight.
         Must be unmistakably not-a-button, or it is the same lie as before. */
      .action-btn[disabled] {
        cursor: not-allowed;
        opacity: 0.5;
      }
      .action-btn[disabled]:hover {
        background: var(--card-background-color, #fff);
      }
      .action-btn.pending {
        font-style: italic;
      }

      /* Guided start form */
      .form-overlay {
        --fc-accent: var(--primary-color);
        padding: 4px 16px 16px;
        border-top: 2px solid var(--fc-accent);
        display: flex;
        flex-direction: column;
        gap: 14px;
      }
      .form-overlay[data-mode="charge"] { --fc-accent: var(--fc-charge); }
      .form-overlay[data-mode="discharge"] { --fc-accent: var(--fc-discharge); }
      .form-head {
        display: flex;
        align-items: center;
        gap: 8px;
        padding-top: 8px;
      }
      .form-back {
        width: 40px;
        height: 40px;
        margin-left: -8px;
        border: none;
        border-radius: 50%;
        background: transparent;
        color: var(--primary-text-color);
        font-size: 20px;
        line-height: 1;
        cursor: pointer;
      }
      .form-title {
        font-size: 16px;
        font-weight: 600;
        color: var(--fc-accent);
      }
      .form-group-title {
        font-size: 12px;
        color: var(--secondary-text-color);
        margin-bottom: 8px;
      }
      .quick-row {
        display: flex;
        gap: 8px;
      }
      .action-btn.quick {
        border-color: var(--fc-accent);
      }
      .form-hint {
        font-size: 11px;
        color: var(--secondary-text-color);
        margin-top: 6px;
      }
      .form-row {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 8px;
      }
      .form-row:last-child {
        margin-bottom: 0;
      }
      .form-row label {
        font-size: 13px;
        min-width: 84px;
        color: var(--secondary-text-color);
      }
      .form-row input {
        flex: 1;
        min-width: 0;
        min-height: 44px;
        box-sizing: border-box;
        padding: 6px 10px;
        border: 1px solid var(--divider-color, #e0e0e0);
        border-radius: 8px;
        font-size: 16px;
        background: var(--card-background-color, #fff);
        color: var(--primary-text-color);
        color-scheme: light dark;
      }
      .form-error {
        font-size: 13px;
        color: var(--error-color, #f44336);
      }
      .form-error[hidden] {
        display: none;
      }
      .form-buttons {
        display: flex;
        gap: 8px;
      }
      .action-btn.primary {
        background: var(--fc-accent);
        border-color: var(--fc-accent);
        color: #fff;
        font-weight: 600;
        text-shadow: 0 1px 1px rgba(0, 0, 0, 0.25);
      }
      .action-btn.primary:hover {
        background: var(--fc-accent);
        filter: brightness(1.08);
      }
    `;
  }

  static getConfigElement() {
    return document.createElement("foxess-control-card-editor");
  }
}

// -- Card editor -----------------------------------------------------------

class FoxESSControlCardEditor extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._config = {};
  }

  setConfig(config) {
    this._config = config || {};
    this._render();
  }

  _render() {
    this.shadowRoot.innerHTML = `
      <style>
        :host { display: block; padding: 8px 0; }
        .row { display: flex; flex-direction: column; margin-bottom: 12px; }
        label { font-size: 12px; font-weight: 500; margin-bottom: 4px;
                color: var(--secondary-text-color); }
        input { padding: 8px; border: 1px solid var(--divider-color);
                border-radius: 4px; font-size: 14px;
                background: var(--card-background-color);
                color: var(--primary-text-color); }
        .hint { font-size: 11px; color: var(--secondary-text-color);
                margin-top: 2px; }
        .toggle-row { display: flex; align-items: center; gap: 8px;
                      margin-bottom: 12px; }
        .toggle-row label { margin-bottom: 0; }
      </style>
      <div class="row">
        <label>Operations Entity</label>
        <input type="text" id="operations_entity"
               value="${this._config.operations_entity || ""}"
               placeholder="sensor.foxess_smart_operations">
        <span class="hint">Auto-discovered if left blank</span>
      </div>
      <div class="row">
        <label>SoC Entity</label>
        <input type="text" id="soc_entity"
               value="${this._config.soc_entity || ""}"
               placeholder="sensor.foxess_battery_soc">
        <span class="hint">Auto-discovered if left blank</span>
      </div>
      <div class="row">
        <label>Freshness Entity</label>
        <input type="text" id="freshness_entity"
               value="${this._config.freshness_entity || ""}"
               placeholder="sensor.foxess_data_freshness">
        <span class="hint">Auto-discovered if left blank</span>
      </div>
      <div class="toggle-row">
        <input type="checkbox" id="show_cancel"
               ${this._config.show_cancel !== false ? "checked" : ""}>
        <label for="show_cancel">Show cancel button during active sessions</label>
      </div>
    `;
    this.shadowRoot.querySelectorAll("input").forEach((input) => {
      input.addEventListener("input", () => this._valueChanged());
    });
  }

  _valueChanged() {
    const cfg = { ...this._config };
    for (const id of ["operations_entity", "soc_entity", "freshness_entity"]) {
      const val = this.shadowRoot.getElementById(id)?.value?.trim();
      if (val) cfg[id] = val;
      else delete cfg[id];
    }
    const showCancel = this.shadowRoot.getElementById("show_cancel")?.checked;
    if (showCancel === false) cfg.show_cancel = false;
    else delete cfg.show_cancel;
    this._config = cfg;
    this.dispatchEvent(
      new CustomEvent("config-changed", { detail: { config: cfg } })
    );
  }
}

customElements.define("foxess-control-card-editor", FoxESSControlCardEditor);

// Register the card
customElements.define("foxess-control-card", FoxESSControlCard);

// Register with HA's card picker
window.customCards = window.customCards || [];
window.customCards.push({
  type: "foxess-control-card",
  name: "FoxESS Control",
  description: "Smart charge & discharge status with progress tracking",
  preview: true,
});

console.info(`%c FoxESS Control Card v${CARD_VERSION} `, "color:#fff;background:#4caf50;font-weight:bold;border-radius:4px;padding:2px 6px");
