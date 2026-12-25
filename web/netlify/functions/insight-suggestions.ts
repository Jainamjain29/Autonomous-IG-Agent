import { authenticateRequest } from './_lib/auth';
import { getConfig, getMissingSecrets } from './_lib/config';
import { decryptFernet } from './_lib/fernet';
import {
  configMissingResponse,
  errorResponse,
  jsonResponse,
  methodNotAllowed,
} from './_lib/response';
import { validateCustomBaseUrl } from './_lib/urlSafety';

interface MetricRow {
  external_post_id: string;
  platform: string;
  posted_at: string | null;
  views: number | null;
  likes: number | null;
  comments: number | null;
  shares: number | null;
  saves: number | null;
  reach: number | null;
}

const PROVIDER_ENDPOINTS: Record<string, string> = {
  openai: 'https://api.openai.com/v1/chat/completions',
  deepseek: 'https://api.deepseek.com/chat/completions',
  groq: 'https://api.groq.com/openai/v1/chat/completions',
};

function computeStats(rows: MetricRow[]) {
  const sum = (k: keyof Pick<MetricRow, 'views' | 'likes' | 'comments' | 'shares' | 'saves' | 'reach'>) => {
    const vals = rows.map((r) => r[k]).filter((v): v is number => typeof v === 'number');
    return vals.length ? vals.reduce((a, b) => a + b, 0) : null;
  };
  const byHour = new Map<number, number[]>();
  for (const r of rows) {
    if (!r.posted_at || typeof r.views !== 'number') continue;
    const h = new Date(r.posted_at).getUTCHours();
    byHour.set(h, [...(byHour.get(h) ?? []), r.views]);
  }
  let bestHourUtc: number | null = null;
  let bestAvg = -1;
  for (const [h, vs] of byHour.entries()) {
    const avg = vs.reduce((a, b) => a + b, 0) / vs.length;
    if (avg > bestAvg) {
      bestAvg = avg;
      bestHourUtc = h;
    }
  }
  const ranked = [...rows]
    .filter((r) => typeof r.views === 'number')
    .sort((a, b) => (b.views ?? 0) - (a.views ?? 0))
    .slice(0, 3)
    .map((r) => ({ id: r.external_post_id, platform: r.platform, views: r.views, likes: r.likes }));

  return {
    post_count: rows.length,
    totals: {
      views: sum('views'),
      likes: sum('likes'),
      comments: sum('comments'),
      shares: sum('shares'),
      saves: sum('saves'),
      reach: sum('reach'),
    },
    best_hour_utc: bestHourUtc,
    best_reels: ranked,
  };
}

export interface InsightSuggestionsDeps {
  env?: NodeJS.ProcessEnv;
  fetchFn?: typeof fetch;
  authenticate?: typeof authenticateRequest;
}

export function createInsightSuggestionsHandler(deps: InsightSuggestionsDeps = {}) {
  return async (req: Request): Promise<Response> => {
    if (req.method.toUpperCase() !== 'POST') return methodNotAllowed(['POST']);

    const env = deps.env ?? process.env;
    const missing = getMissingSecrets(['SUPABASE_SECRET_KEY', 'SETTINGS_MASTER_KEY'], env);
    if (missing.length > 0) return configMissingResponse(missing);

    const config = getConfig(env);
    const serviceKey = config.supabaseSecretKey!;
    const masterKey = config.settingsMasterKey!;
    const fetchImpl = deps.fetchFn ?? fetch;

    const auth = deps.authenticate
      ? await deps.authenticate(req, { supabaseUrl: config.supabaseUrl, apiKey: serviceKey, fetchFn: fetchImpl, env })
      : await authenticateRequest(req, { supabaseUrl: config.supabaseUrl, apiKey: serviceKey, fetchFn: fetchImpl, env });
    if (!auth.ok) return auth.response;

    const userId = auth.user.id;
    const restHeaders = {
      apikey: serviceKey,
      Authorization: `Bearer ${serviceKey}`,
      'Content-Type': 'application/json',
    };

    // Enforce once-a-day limit per user.
    const dayAgo = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString();
    const recentResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/insight_suggestions?user_id=eq.${encodeURIComponent(userId)}&created_at=gte.${encodeURIComponent(dayAgo)}&order=created_at.desc&limit=1`,
      { headers: restHeaders },
    );
    if (recentResp.ok) {
      const recent = (await recentResp.json()) as Array<{ created_at: string }>;
      if (recent.length > 0) {
        return errorResponse('Suggestions can be generated once every 24 hours.', 429);
      }
    }

    const metricsResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/post_metrics?user_id=eq.${encodeURIComponent(userId)}&select=external_post_id,platform,posted_at,views,likes,comments,shares,saves,reach`,
      { headers: restHeaders },
    );
    const rows = metricsResp.ok ? ((await metricsResp.json()) as MetricRow[]) : [];
    if (rows.length < 5) {
      return errorResponse('Not enough data yet (need at least 5 posts with metrics).', 400);
    }

    const settingResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/agent_settings?user_id=eq.${encodeURIComponent(userId)}&agent=eq.insight&limit=1`,
      { headers: restHeaders },
    );
    const settings = settingResp.ok
      ? ((await settingResp.json()) as Array<{ provider: string; model: string }>)
      : [];
    const provider = settings[0]?.provider ?? 'gemini';
    const model = settings[0]?.model ?? 'gemini-2.5-flash';

    const keyResp = await fetchImpl(
      `${config.supabaseUrl}/rest/v1/api_keys?user_id=eq.${encodeURIComponent(userId)}&provider=eq.${encodeURIComponent(provider)}&select=agent,ciphertext,base_url`,
      { headers: restHeaders },
    );
    const keys = keyResp.ok
      ? ((await keyResp.json()) as Array<{ agent: string | null; ciphertext: string; base_url?: string }>)
      : [];
    const chosenKey = keys.find((k) => k.agent === 'insight') ?? keys.find((k) => !k.agent);
    if (!chosenKey?.ciphertext) {
      return errorResponse(`Add your ${provider} API key in AI Settings first.`, 400);
    }

    let apiKey = '';
    try {
      apiKey = decryptFernet(chosenKey.ciphertext, masterKey);
    } catch {
      return errorResponse('Could not read your saved API key. Please re-save it in AI Settings.', 500);
    }

    const snapshot = computeStats(rows);
    const prompt = [
      'You are an analytics assistant explaining pre-computed creator metrics.',
      'Do NOT invent numbers. Use ONLY the JSON metrics provided.',
      'Return strict JSON with keys: "summary" (1-2 sentences) and "suggestions" (array of 3 objects with "title", "reason", "idea_topic").',
      `Metrics JSON: ${JSON.stringify(snapshot)}`,
    ].join('\n');

    let rawText = '';
    try {
      if (provider === 'gemini') {
        const resp = await fetchImpl(
          `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'x-goog-api-key': apiKey },
            body: JSON.stringify({
              contents: [{ parts: [{ text: prompt }] }],
              generationConfig: { responseMimeType: 'application/json' },
            }),
            signal: AbortSignal.timeout(25_000),
          },
        );
        if (!resp.ok) throw new Error(`Gemini HTTP ${resp.status}`);
        const data = (await resp.json()) as {
          candidates?: Array<{ content?: { parts?: Array<{ text?: string }> } }>;
        };
        rawText = data.candidates?.[0]?.content?.parts?.[0]?.text ?? '';
      } else if (provider === 'claude') {
        const resp = await fetchImpl('https://api.anthropic.com/v1/messages', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'x-api-key': apiKey,
            'anthropic-version': '2023-06-01',
          },
          body: JSON.stringify({
            model,
            max_tokens: 800,
            messages: [{ role: 'user', content: prompt }],
          }),
          signal: AbortSignal.timeout(25_000),
        });
        if (!resp.ok) throw new Error(`Claude HTTP ${resp.status}`);
        const data = (await resp.json()) as { content?: Array<{ text?: string }> };
        rawText = data.content?.[0]?.text ?? '';
      } else {
        let endpoint = PROVIDER_ENDPOINTS[provider];
        if (provider === 'custom') {
          const base = String(chosenKey.base_url ?? '').trim().replace(/\/+$/, '');
          await validateCustomBaseUrl(base);
          endpoint = `${base}/chat/completions`;
        }
        if (!endpoint) return errorResponse('Unsupported AI provider for Insights.', 400);
        const resp = await fetchImpl(endpoint, {
          method: 'POST',
          redirect: 'manual',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${apiKey}` },
          body: JSON.stringify({
            model,
            messages: [{ role: 'user', content: prompt }],
            response_format: { type: 'json_object' },
          }),
          signal: AbortSignal.timeout(25_000),
        });
        if (!resp.ok) throw new Error(`Provider HTTP ${resp.status}`);
        const data = (await resp.json()) as {
          choices?: Array<{ message?: { content?: string } }>;
        };
        rawText = data.choices?.[0]?.message?.content ?? '';
      }
    } catch {
      return errorResponse('Your AI provider could not generate suggestions right now.', 502);
    }

    let parsed: { summary?: string; suggestions?: Array<{ title?: string; reason?: string; idea_topic?: string }> } = {};
    try {
      const cleaned = rawText.trim().replace(/^```(?:json)?\s*/i, '').replace(/```\s*$/, '');
      parsed = JSON.parse(cleaned) as typeof parsed;
    } catch {
      parsed = { summary: rawText.slice(0, 400), suggestions: [] };
    }

    const summary = String(parsed.summary ?? '').slice(0, 600);
    const suggestions = Array.isArray(parsed.suggestions)
      ? parsed.suggestions.slice(0, 3).map((s) => ({
          title: String(s.title ?? '').slice(0, 120),
          reason: String(s.reason ?? '').slice(0, 280),
          idea_topic: String(s.idea_topic ?? s.title ?? '').slice(0, 200),
        }))
      : [];
    const createdAt = new Date().toISOString();

    await fetchImpl(`${config.supabaseUrl}/rest/v1/insight_suggestions`, {
      method: 'POST',
      headers: { ...restHeaders, Prefer: 'return=minimal' },
      body: JSON.stringify({
        user_id: userId,
        summary,
        suggestions,
        metrics_snapshot: snapshot,
        model_used: `${provider}/${model}`,
        created_at: createdAt,
      }),
    });

    return jsonResponse({ summary, suggestions, model_used: `${provider}/${model}`, created_at: createdAt });
  };
}

export default createInsightSuggestionsHandler();
