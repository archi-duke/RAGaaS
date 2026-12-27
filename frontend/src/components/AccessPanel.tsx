import React, { useCallback, useEffect, useState } from 'react';
import { Check, X, Plus, Trash2 } from 'lucide-react';
import { accessApi } from '../services/api';
import { ROLE, TYPE, errorText } from './accessLabels';

// KB 접근 탭 (docs/design/agent/design-kb-access.md): 등록·신청·설정과 막힌 요청 기록

interface Grant {
    id: string; subject_type: string; subject_id: string; role: string; reason: string;
    requested_by: string; verified: boolean; expires_at: string | null; updated_at: string;
}
interface Denial {
    user_id: string; agent_id: string; app_id: string; run_mode: string; action: string;
    reasons: string[]; enforced: boolean; hits: number; last_at: string;
}

const RUN_MODE: Record<string, string> = { unattended: ' (무인)', delegated: ' (위임)' };
const ACTION: Record<string, string> = { read: '조회', write: '편집', manage: '관리' };
const REASON: Record<string, string> = {
    user_not_registered: '사용자 등록(또는 필요한 역할) 없음', user_missing: '사용자를 알 수 없음',
    agent_not_registered: 'Agent 등록 없음', app_not_registered: '앱 등록 없음',     // 예전 기록에만 남아 있음
    internal_token: '내부용 토큰으로는 조회할 수 없음',
    audience_missing: '받는 사람을 알 수 없음', audience_not_registered: '받는 사람 중 등록되지 않은 사람 있음',
    unattended_not_allowed: '무인 실행이 꺼져 있음', service_read_only: 'Agent·앱은 읽기만 가능',
    identity_not_verified: '신원이 확인되지 않음', authority_unavailable: '셸 플랫폼에서 권한을 확인하지 못함',
};
const EVENT: Record<string, string> = {
    'grant.add': '등록', 'grant.revoke': '해제', request: '신청', 'request.approve': '승인', 'request.reject': '거절', settings: '설정 변경',
};

const cell: React.CSSProperties = { padding: '0.35rem 0.5rem', borderBottom: '1px solid #e2e8f0', textAlign: 'left', fontSize: '0.8rem', overflowWrap: 'anywhere' };
const btn: React.CSSProperties = { display: 'inline-flex', alignItems: 'center', gap: '0.25rem', fontSize: '0.75rem', padding: '0.2rem 0.5rem' };
const input: React.CSSProperties = { fontSize: '0.8rem', padding: '0.3rem 0.4rem', border: '1px solid #cbd5e1', borderRadius: '4px' };
const note: React.CSSProperties = { fontSize: '0.78rem', color: '#64748b', margin: 0 };
const when = (s: string) => new Date(s).toLocaleString('ko-KR', { dateStyle: 'short', timeStyle: 'short' });
const subject = (g: Grant) => (g.subject_type === 'group' && g.subject_id === 'everyone' ? '모든 사용자' : g.subject_type === 'authority' ? g.subject_id.replace('>=', ' ≥ ') : g.subject_id);
const unused = (g: Grant) => g.subject_type === 'agent' || g.subject_type === 'app';

export default function AccessPanel({ kbId }: { kbId: string }) {
    const [data, setData] = useState<any>(null);
    const [denials, setDenials] = useState<Denial[]>([]);
    const [events, setEvents] = useState<any[]>([]);
    const [msg, setMsg] = useState<{ text: string; error: boolean } | null>(null);
    const [busy, setBusy] = useState(false);
    const [type, setType] = useState('user');
    const [sid, setSid] = useState('');
    const [cond, setCond] = useState({ app: 'agent_plt', code: '', level: '1' });
    const [role, setRole] = useState('reader');
    const [expires, setExpires] = useState('');
    const [confirming, setConfirming] = useState<string | null>(null);

    const load = useCallback(async () => {
        try {
            const [a, d, e] = await Promise.all([accessApi.overview(kbId), accessApi.denials(kbId), accessApi.events(kbId)]);
            setData(a.data); setDenials(d.data); setEvents(e.data);
        } catch (e) { setMsg({ text: errorText(e), error: true }); }
    }, [kbId]);
    useEffect(() => { load(); }, [load]);

    const run = async (fn: () => Promise<any>, ok: string) => {
        setBusy(true); setMsg(null);
        try { await fn(); setMsg({ text: ok, error: false }); await load(); return true; }
        catch (e) { setMsg({ text: errorText(e), error: true }); return false; }
        finally { setBusy(false); setConfirming(null); }
    };

    const personal = type === 'user';
    const subjectId = type === 'group' ? 'everyone'
        : type === 'authority' ? (cond.app.trim() && cond.code.trim() && cond.level ? `${cond.app.trim()}:${cond.code.trim()}>=${cond.level}` : '')
        : sid.trim();
    const add = async () => {
        const ok = await run(() => accessApi.grant(kbId, {
            subject_type: type, subject_id: subjectId, role: personal ? role : 'reader',
            expires_at: expires ? new Date(`${expires}T23:59:59`).toISOString() : null,
        }), '등록했습니다.');
        if (ok) { setSid(''); setCond((c) => ({ ...c, code: '' })); setExpires(''); }
    };

    if (!data) return <div className="card" style={{ padding: '1rem' }}>{msg ? msg.text : '불러오는 중…'}</div>;
    const { settings, grants, requests, mode, authority_ready: authorityReady } = data as { settings: any; grants: Grant[]; requests: Grant[]; mode: string; authority_ready: boolean };
    const toggle = (key: 'discoverable' | 'allow_unattended', label: string, help: string) => (
        <label style={{ display: 'flex', gap: '0.5rem', alignItems: 'flex-start', fontSize: '0.85rem' }}>
            <input type="checkbox" checked={settings[key]} disabled={busy} style={{ marginTop: '0.2rem' }}
                onChange={(e) => run(() => accessApi.settings(kbId, { [key]: e.target.checked }), '설정을 바꿨습니다.')} />
            <span>{label}<br /><span style={{ fontSize: '0.75rem', color: '#64748b' }}>{help}</span></span>
        </label>
    );

    return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
            {mode !== 'enforce' && (
                <div className="card" style={{ padding: '0.7rem 0.9rem', background: '#fffbeb', borderColor: '#fcd34d', fontSize: '0.83rem' }}>
                    등록한 내용은 아직 조회를 막지 않습니다. 적용되면 막힐 요청을 아래 기록에 모으고 있습니다.
                </div>
            )}
            {msg && <div role="status" style={{ fontSize: '0.83rem', color: msg.error ? '#b91c1c' : '#15803d' }}>{msg.text}</div>}

            {requests.length > 0 && (
                <section className="card" style={{ padding: '0.9rem' }}>
                    <h4 style={{ margin: '0 0 0.5rem' }}>신청 {requests.length}건</h4>
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}><tbody>
                        {requests.map((g) => (
                            <tr key={g.id}>
                                <td style={cell}>{subject(g)}</td><td style={cell}>{ROLE[g.role]}</td>
                                <td style={cell}>{g.reason}</td><td style={cell}>{when(g.updated_at)}</td>
                                <td style={{ ...cell, whiteSpace: 'nowrap' }}>
                                    <button className="btn btn-primary" style={btn} disabled={busy} onClick={() => run(() => accessApi.decide(kbId, g.id, true), '승인했습니다.')}><Check size={13} /> 승인</button>{' '}
                                    <button className="btn btn-secondary" style={btn} disabled={busy} onClick={() => run(() => accessApi.decide(kbId, g.id, false), '거절했습니다.')}><X size={13} /> 거절</button>
                                </td>
                            </tr>
                        ))}
                    </tbody></table>
                </section>
            )}

            <section className="card" style={{ padding: '0.9rem', display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
                <h4 style={{ margin: 0 }}>등록</h4>
                <p style={note}>Agent나 앱을 거친 조회도 <b>그 사용자의 권한</b>으로 판정합니다. Agent는 따로 등록하지 않습니다.</p>
                <div style={{ display: 'flex', gap: '0.4rem', flexWrap: 'wrap', alignItems: 'center' }}>
                    <select aria-label="종류" style={input} value={type} onChange={(e) => setType(e.target.value)}>
                        <option value="user">사용자</option><option value="group">모든 사용자</option>
                        <option value="authority" disabled={!authorityReady}>권한 조건{authorityReady ? '' : ' (연결 안 됨)'}</option>
                    </select>
                    {type === 'authority' && <>
                        <input aria-label="앱" style={{ ...input, width: '7rem' }} value={cond.app} onChange={(e) => setCond({ ...cond, app: e.target.value })} placeholder="앱" />
                        <input aria-label="권한 코드" style={{ ...input, width: '9rem' }} value={cond.code} onChange={(e) => setCond({ ...cond, code: e.target.value })} placeholder="권한 코드 (AGENT)" />
                        <label style={{ fontSize: '0.78rem', color: '#64748b' }}>레벨 <input type="number" min={1} max={9999} style={{ ...input, width: '4.5rem' }} value={cond.level} onChange={(e) => setCond({ ...cond, level: e.target.value })} /> 이상</label>
                    </>}
                    {type !== 'group' && type !== 'authority' && <input aria-label="ID" style={{ ...input, flex: '1 1 12rem' }} value={sid} onChange={(e) => setSid(e.target.value)}
                        placeholder="사용자 ID" />}
                    {personal && <select aria-label="역할" style={input} value={role} onChange={(e) => setRole(e.target.value)}>
                        {Object.entries(ROLE).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
                    </select>}
                    <label style={{ fontSize: '0.78rem', color: '#64748b' }}>만료일(선택) <input type="date" style={input} value={expires} onChange={(e) => setExpires(e.target.value)} /></label>
                    <button className="btn btn-primary" style={btn} disabled={busy || !subjectId} onClick={add}><Plus size={13} /> 등록</button>
                </div>
                {grants.length === 0 ? <p style={note}>아직 등록이 없습니다.</p> : (
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                        <thead><tr>{['종류', 'ID', '역할', '만료', ''].map((h, i) => <th key={i} style={{ ...cell, color: '#64748b' }}>{h}</th>)}</tr></thead>
                        <tbody>{grants.map((g) => (
                            <tr key={g.id}>
                                <td style={cell}>{TYPE[g.subject_type]}</td>
                                <td style={cell}>{subject(g)}{unused(g) ? <div style={{ fontSize: '0.72rem', color: '#64748b' }}>더는 쓰지 않는 등록입니다. 판정에 영향이 없습니다.</div> : !g.verified && <div style={{ fontSize: '0.72rem', color: '#b45309' }}>등록한 사람의 신원이 확인되지 않음. 적용 전에 다시 등록해야 합니다.</div>}</td>
                                <td style={cell}>{ROLE[g.role]}</td>
                                <td style={cell}>{g.expires_at ? `${when(g.expires_at)}${new Date(g.expires_at) < new Date() ? ' (지남)' : ''}` : '없음'}</td>
                                <td style={{ ...cell, textAlign: 'right', whiteSpace: 'nowrap' }}>
                                    {confirming === g.id ? <>
                                        <button className="btn btn-primary" style={btn} disabled={busy} onClick={() => run(() => accessApi.revoke(kbId, g.id), '해제했습니다.')}>해제 확인</button>{' '}
                                        <button className="btn btn-secondary" style={btn} onClick={() => setConfirming(null)}>취소</button>
                                    </> : <button className="btn btn-secondary" style={btn} disabled={busy} onClick={() => setConfirming(g.id)}><Trash2 size={13} /> 해제</button>}
                                </td>
                            </tr>
                        ))}</tbody>
                    </table>
                )}
            </section>

            <section className="card" style={{ padding: '0.9rem', display: 'flex', flexDirection: 'column', gap: '0.6rem' }}>
                <h4 style={{ margin: 0 }}>설정</h4>
                {toggle('discoverable', '목록에 보임', '끄면 권한 없는 사람에게는 KB 이름도 보이지 않고 신청도 받지 않습니다.')}
                {settings.allow_unattended && !settings.unattended_verified && <p style={{ ...note, color: '#b45309' }}>무인 실행을 켠 사람의 신원이 확인되지 않았습니다. 적용 전에 껐다가 다시 켜야 합니다.</p>}
                {toggle('allow_unattended', '무인 실행 허용', '예약이나 webhook처럼 사람 없이 도는 Agent가 조회할 수 있습니다. 받는 사람도 모두 등록되어 있어야 합니다.')}
            </section>

            <section className="card" style={{ padding: '0.9rem' }}>
                <h4 style={{ margin: '0 0 0.3rem' }}>{mode === 'enforce' ? '막힌 요청' : '적용되면 막힐 요청'}</h4>
                <p style={note}>같은 요청자끼리 묶어 30일 동안 보관합니다.</p>
                {denials.length === 0 ? <p style={{ ...note, marginTop: '0.5rem' }}>기록이 없습니다.</p> : (
                    <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                        <thead><tr>{['누가', '하려던 일', '이유', '횟수', '마지막'].map((h) => <th key={h} style={{ ...cell, color: '#64748b' }}>{h}</th>)}</tr></thead>
                        <tbody>{denials.map((d, i) => (
                            <tr key={i}>
                                <td style={cell}>{[d.user_id, d.agent_id && `Agent ${d.agent_id}`, d.app_id && `앱 ${d.app_id}`].filter(Boolean).join(' · ') || '알 수 없음'}</td>
                                <td style={cell}>{ACTION[d.action] || d.action}{RUN_MODE[d.run_mode] || ''}</td>
                                <td style={cell}>{d.reasons.map((r) => REASON[r] || r).join(', ')}</td>
                                <td style={cell}>{d.hits}</td><td style={cell}>{when(d.last_at)}</td>
                            </tr>
                        ))}</tbody>
                    </table>
                )}
            </section>

            {events.length > 0 && (
                <details className="card" style={{ padding: '0.9rem' }}>
                    <summary style={{ cursor: 'pointer', fontSize: '0.85rem' }}>변경 기록 {events.length}건</summary>
                    <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: '0.5rem' }}><tbody>
                        {events.map((e, i) => (
                            <tr key={i}><td style={cell}>{when(e.at)}</td><td style={cell}>{e.actor || '알 수 없음'}{e.verified ? '' : ' (신원 미확인)'}</td>
                                <td style={cell}>{EVENT[e.action] || e.action}</td><td style={cell}>{e.detail}</td></tr>
                        ))}
                    </tbody></table>
                </details>
            )}
        </div>
    );
}
