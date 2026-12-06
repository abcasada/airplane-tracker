<script lang="ts">
  import { onDestroy, onMount } from 'svelte'
  import { errorMessage, get, post } from '../lib/api'
  import { fmtAlt, fmtTime } from '../lib/format'
  import type { WatchEntry } from '../lib/types'

  let { filterId, dirty }: { filterId: number; dirty: boolean } = $props()

  // What the on-demand FR24 lookup answered, shown in one line per aircraft.
  interface FR24Flight {
    callsign: string | null
    registration: string | null
    alt_ft: number
    pos_time: number
    estimated: boolean
    orig_icao: string | null
    orig_iata: string | null
    dest_icao: string | null
    dest_iata: string | null
  }
  interface FR24Answer {
    flights: FR24Flight[]
    from_cache: boolean
    credits: number
    attribution: { label: string; url: string }
  }

  let entries = $state<WatchEntry[] | null>(null)
  let fr24 = $state<{ enabled: boolean; perFlight: number } | null>(null)
  let busy = $state<Record<string, boolean>>({})
  let answers = $state<Record<string, FR24Answer>>({})
  let errors = $state<Record<string, string>>({})
  let timer: ReturnType<typeof setInterval> | undefined

  async function load() {
    try {
      entries = (await get<WatchEntry[]>('/api/watch')).filter((e) => e.filter_ids.includes(filterId))
    } catch {
      entries = null
    }
  }

  async function loadFR24() {
    try {
      const s = await get<{ configured: boolean; status: { enabled: boolean; credits_per_flight: number } | null }>('/api/fr24')
      fr24 = s.configured && s.status ? { enabled: s.status.enabled, perFlight: s.status.credits_per_flight } : null
    } catch {
      fr24 = null
    }
  }

  const key = (e: WatchEntry) => e.kind + ':' + e.value

  async function lookup(e: WatchEntry) {
    const k = key(e)
    busy[k] = true
    errors[k] = ''
    try {
      // The server checks the switch and the monthly credit cap; a hex becomes its registration.
      answers[k] = await post<FR24Answer>('/api/fr24/lookup', e.kind === 'reg' ? { registration: e.value } : { hex: e.value })
      await load()
    } catch (err) {
      errors[k] = errorMessage(err)
    } finally {
      busy[k] = false
    }
  }

  const airport = (icao: string | null, iata: string | null) => icao || iata || '?'

  onMount(() => {
    load()
    loadFR24()
    timer = setInterval(load, 30000)
  })
  onDestroy(() => clearInterval(timer))
</script>

{#if entries && entries.length}
  <section class="card stack">
    <h2>Following anywhere</h2>
    <p class="muted small">
      Registrations and hex codes in this filter are looked up wherever they fly, every minute.
      {#if dirty}Save to apply your changes.{/if}
    </p>
    <ul class="watch">
      {#each entries as e (key(e))}
        {@const k = key(e)}
        {@const answer = answers[k]}
        <li>
          <div class="line">
            <strong class="mono">{e.value}</strong>
            {#if e.live}
              <span class="badge ok">flying</span>
              <span class="small">
                {e.live.near ?? ''} · {fmtAlt(e.live.altitude_ft, e.live.on_ground)}
                {e.live.callsign ? `· ${e.live.callsign}` : ''}
                {#if e.lost}<span class="muted">· free feeds lost it{e.live.sources.includes('fr24') ? ', position from Flightradar24' : ''}</span>{/if}
              </span>
              <a class="small" href={`#/aircraft/${e.live.hex}`}>details</a>
            {:else if e.resolved}
              <span class="muted small">not seen right now ({e.hexes.join(', ')})</span>
            {:else}
              <span class="muted small">not in the aircraft database; checking by registration every 5 min</span>
            {/if}
            {#if e.lost && fr24?.enabled}
              <button class="small" disabled={busy[k]} onclick={() => lookup(e)} title={`Uses about ${fr24.perFlight} credits unless cached in the last minute`}>
                {busy[k] ? 'Looking up…' : 'Look up on FR24'}
              </button>
            {/if}
          </div>
          {#if errors[k]}<div class="error small">{errors[k]}</div>{/if}
          {#if answer}
            <div class="small muted">
              {#each answer.flights as f, i (i)}
                {i ? ' · ' : ''}Flightradar24: {f.callsign ?? f.registration ?? '?'} · {fmtAlt(f.alt_ft, f.alt_ft <= 0)}
                {#if f.orig_icao || f.orig_iata || f.dest_icao || f.dest_iata}· {airport(f.orig_icao, f.orig_iata)} → {airport(f.dest_icao, f.dest_iata)}{/if}
                · {f.estimated ? 'estimated' : 'position'} at {fmtTime(f.pos_time)}
              {:else}
                Flightradar24 doesn't see it right now.
              {/each}
              · {answer.from_cache ? 'from the cache' : `${answer.credits} credits`} ·
              <a href={answer.attribution.url} target="_blank" rel="noopener noreferrer">{answer.attribution.label}</a>
            </div>
          {/if}
        </li>
      {/each}
    </ul>
  </section>
{/if}

<style>
  .watch {
    list-style: none;
    padding: 0;
    margin: 0;
    display: grid;
    gap: 6px;
  }
  .watch .line {
    display: flex;
    gap: 8px;
    align-items: baseline;
    flex-wrap: wrap;
  }
</style>
