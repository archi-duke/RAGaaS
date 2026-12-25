import { useCallback, useEffect, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { accessApi } from '../services/api';
import { ROLE, errorText } from '../components/accessLabels';

// 접근 신청 화면: Agent·앱이 권한이 없을 때 안내하는 주소 (/ragaas/request-access/{kb_id})
export default function RequestAccess() {
    const { id = '' } = useParams<{ id: string }>();
    const [name, setName] = useState('');
    const [me, setMe] = useState<any>(null);
    const [role, setRole] = useState('reader');
    const [reason, setReason] = useState('');
    const [error, setError] = useState('');
    const [busy, setBusy] = useState(false);

    const load = useCallback(async () => {
        try {
            const [m, c] = await Promise.all([accessApi.me(id), accessApi.catalog()]);
            setMe(m.data);
            setName(c.data.find((k: any) => k.kb_id === id)?.name || id);
        } catch (e) { setError(errorText(e)); }
    }, [id]);
    useEffect(() => { load(); }, [load]);

    const submit = async (ev: React.FormEvent) => {
        ev.preventDefault();
        setBusy(true); setError('');
        try { await accessApi.request(id, { role, reason: reason.trim() }); await load(); }
        catch (e) { setError(errorText(e)); }
        finally { setBusy(false); }
    };

    const field = { width: '100%', padding: '0.45rem', border: '1px solid #cbd5e1', borderRadius: '4px', boxSizing: 'border-box' as const };
    const registered = me && (me.allowed ?? me.would_allow);
    return (
        <div className="container" style={{ maxWidth: '36rem' }}>
            <div className="card" style={{ padding: '1.25rem', display: 'flex', flexDirection: 'column', gap: '0.8rem' }}>
                <h2 style={{ margin: 0 }}>KB 접근 신청</h2>
                {error && <div role="alert" style={{ color: '#b91c1c', fontSize: '0.88rem' }}>{error}</div>}
                {!me && !error && <div>불러오는 중…</div>}
                {me && <div><b>{name}</b><div style={{ fontSize: '0.85rem', color: '#64748b' }}>신청자: {me.user_id || '알 수 없음'}</div></div>}
                {registered && <div>이미 볼 수 있는 KB입니다. <Link to={`/kb/${id}`}>KB 열기</Link></div>}
                {me && !registered && me.my_status === 'requested' && <div>{ROLE[me.my_role]} 권한을 신청했습니다. KB 담당자가 승인하면 볼 수 있습니다.</div>}
                {me && !registered && me.my_status !== 'requested' && (
                    <form onSubmit={submit} style={{ display: 'flex', flexDirection: 'column', gap: '0.7rem' }}>
                        {me.my_status === 'rejected' && <div style={{ fontSize: '0.88rem' }}>지난 신청은 거절되었습니다. 다시 신청할 수 있습니다.</div>}
                        <label>역할
                            <select style={field} value={role} onChange={(e) => setRole(e.target.value)}>
                                <option value="reader">읽기: 검색과 문서 보기</option><option value="editor">편집: 문서와 설정 바꾸기</option>
                            </select>
                        </label>
                        <label>신청 이유
                            <textarea style={field} rows={3} maxLength={500} required value={reason} onChange={(e) => setReason(e.target.value)} />
                        </label>
                        <button className="btn btn-primary" type="submit" disabled={busy || !reason.trim()}>신청</button>
                    </form>
                )}
            </div>
        </div>
    );
}
