import { useQuery } from '@tanstack/react-query';
import * as Clipboard from 'expo-clipboard';
import { useFocusEffect, useRouter } from 'expo-router';
import React, { useCallback, useRef, useState } from 'react';
import { Modal, Pressable, Text, View } from 'react-native';
import QRCode from 'react-native-qrcode-svg';
import { SafeAreaView } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';
import { Banner, Body, Button, Card, Screen, Title } from '../../src/components/ui';
import { api, messageOf } from '../../src/lib/api';
import { useAuth } from '../../src/lib/auth';
import { formatMoney } from '../../src/lib/format';
import { BillingSummary, Payment } from '../../src/lib/types';
import { colors, radius, spacing } from '../../src/theme';

type Patient = { kind: 'holder' | 'dependent'; id: number; full_name: string };
type Options = { eligible: boolean; family_size: number; fee_exempt: boolean; consultation_fee: string; patients: Patient[] };
type Charge = { fee_exempt: boolean; patient_kind: Patient['kind']; patient_id: number; payment: Payment | null };
const simulator = __DEV__ || process.env.EXPO_PUBLIC_ENABLE_PAYMENT_SIMULATOR === 'true';
const keyOf = (p: Patient) => `${p.kind}:${p.id}`;

export default function TelemedicineScreen() {
  const { user } = useAuth();
  const router = useRouter();
  const allowed = user?.role === 'beneficiary';
  const [focused, setFocused] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [payment, setPayment] = useState<Payment | null>(null);
  const [html, setHtml] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const generation = useRef(0);
  const locked = useRef(false);
  const options = useQuery({ queryKey: ['telemedicine-options', user?.id], queryFn: () => api<Options>('/billing/telemedicine/options/'), enabled: allowed && focused });
  const billing = useQuery({ queryKey: ['telemedicine-billing', user?.id], queryFn: () => api<BillingSummary>('/billing/me/'), enabled: allowed && focused });
  const status = useQuery({
    queryKey: ['telemedicine-payment', user?.id, payment?.id],
    queryFn: () => api<Payment>(`/billing/payments/${payment!.id}/`),
    enabled: allowed && focused && payment?.status === 'pending',
    refetchInterval: q => q.state.data?.status === 'paid' || q.state.data?.status === 'expired' ? false : 5000,
  });
  const current = payment?.status === 'paid' ? payment : status.data ?? payment;
  const patient = options.data?.patients.find(p => keyOf(p) === selected);
  const eligible = options.data?.eligible === true && !options.isError;
  const { refetch } = options;
  useFocusEffect(useCallback(() => {
    setFocused(true);
    if (allowed) void refetch();
    return () => { generation.current++; locked.current = false; setFocused(false); setHtml(null); setBusy(false); setError(null); };
  }, [allowed, user?.id, refetch]));
  React.useEffect(() => {
    generation.current++; locked.current = false; setBusy(false); setSelected(null); setPayment(null); setHtml(null); setError(null); setCopied(false);
  }, [user?.id]);

  async function run(action: (valid: () => boolean) => Promise<void>) {
    if (locked.current) return;
    locked.current = true;
    const id = ++generation.current;
    const valid = () => generation.current === id;
    setBusy(true); setError(null);
    try { await action(valid); }
    catch (e) { if (valid()) setError(messageOf(e)); }
    finally { if (valid()) { locked.current = false; setBusy(false); } }
  }
  async function authorize(p: Patient, paymentId: number | null, valid: () => boolean) {
    const auth = await api<{ token: string; expires_at: string }>('/billing/telemedicine/authorizations/', {
      method: 'POST', body: { patient_kind: p.kind, patient_id: p.id, payment_id: paymentId },
    });
    if (!valid()) return;
    const result = await api<{ mode: 'simulated'; html: string }>('/billing/telemedicine/access/', { method: 'POST', body: { token: auth.token } });
    if (!valid()) return;
    if (result.mode !== 'simulated' || typeof result.html !== 'string') throw new Error('Prestador indisponível.');
    setHtml(result.html); setPayment(null); setSelected(null); setCopied(false);
  }
  function proceed() {
    if (!patient || !eligible) return;
    const p = patient;
    void run(async valid => {
      if (current?.status === 'paid') { await authorize(p, current.id, valid); return; }
      if (options.data?.fee_exempt && !current) { await authorize(p, null, valid); return; }
      const charge = await api<Charge>('/billing/telemedicine/charges/', { method: 'POST', body: { patient_kind: p.kind, patient_id: p.id } });
      if (!valid()) return;
      if (charge.patient_kind !== p.kind || charge.patient_id !== p.id) throw new Error('Paciente divergente na cobrança.');
      if (charge.fee_exempt && !charge.payment) { await authorize(p, null, valid); return; }
      if (!charge.payment) throw new Error('Cobrança indisponível.');
      setPayment(charge.payment); setCopied(false);
    });
  }
  if (!allowed) return <Screen><Banner kind="error">Acesso exclusivo para beneficiários.</Banner></Screen>;
  return <Screen>
    <Title>Telemedicina</Title>
    <Body muted>Atendimento médico online, sem carência.</Body>
    {options.isPending || options.isFetching && !options.data ? <Body>Consultando seu grupo familiar...</Body> : options.isError ? <>
      <Banner kind="error">{messageOf(options.error)}</Banner><Button title="Tentar novamente" onPress={() => { void refetch(); }} />
    </> : !eligible ? <Card>
      <Banner kind="info">Benefício bloqueado</Banner><Body>Regularize sua contribuição para liberar o atendimento.</Body>
      {billing.data?.can_renew ? <Button title="Pagar contribuição" onPress={() => router.push('/pay')} /> : null}
    </Card> : <>
      <Card><Banner kind="success">Benefício disponível</Banner><Body>Grupo familiar: {options.data?.family_size} integrantes</Body>
        <Body>{options.data?.fee_exempt ? 'Todos os integrantes são isentos da taxa.' : `Taxa por consulta: ${formatMoney(options.data?.consultation_fee ?? '20')}`}</Body>
      </Card>
      <Card><Title>Quem irá se consultar?</Title>
        {options.data?.patients.map(p => <Pressable key={keyOf(p)} accessibilityRole="radio" accessibilityState={{ checked: selected === keyOf(p), disabled: busy || !!payment }} disabled={busy || !!payment} onPress={() => { setSelected(keyOf(p)); setError(null); }} style={{ padding: spacing.md, borderWidth: 1, borderColor: selected === keyOf(p) ? colors.primary : colors.border, borderRadius: radius.md, marginBottom: spacing.sm }}>
          <Text style={{ color: colors.text, fontWeight: '600' }}>{selected === keyOf(p) ? '● ' : '○ '}{p.full_name}</Text><Body muted>{p.kind === 'holder' ? 'Titular' : 'Dependente'}</Body>
        </Pressable>)}
      </Card>
      {current && patient ? <Card>
        <Title>Pagamento da consulta</Title><Body>Paciente: {patient.full_name}</Body><Body>Valor: {formatMoney(current.amount)}</Body>
        {current.status === 'paid' ? <><Banner kind="success">Pagamento confirmado.</Banner><Button title="Acessar telemedicina" loading={busy} onPress={proceed} /></> : current.status === 'expired' ? <><Banner kind="info">Cobrança expirada.</Banner><Button title="Gerar novo PIX" loading={busy} onPress={proceed} /></> : <>
          {current.pix_copy_paste ? <><View style={{ alignItems: 'center', backgroundColor: '#fff', padding: spacing.md, marginVertical: spacing.md }}><QRCode value={current.pix_copy_paste} size={200} /></View>
          <Button title={copied ? 'Código copiado!' : 'Copiar código PIX'} disabled={busy} onPress={() => { void run(async valid => { await Clipboard.setStringAsync(current.pix_copy_paste); if (valid()) setCopied(true); }); }} /></> : null}
          <Banner kind="info">Aguardando confirmação do pagamento.</Banner>
          {status.isError ? <Banner kind="error">{messageOf(status.error)}</Banner> : null}
          <Button title="Verificar pagamento" variant="outline" disabled={busy} onPress={() => { void status.refetch(); }} />
          {simulator ? <Button title="Simular pagamento (apenas em testes)" variant="outline" loading={busy} onPress={() => { void run(async valid => { const paid = await api<Payment>('/billing/dev/simulate-payment/', { method: 'POST', body: { txid: current.txid } }); if (valid()) setPayment(paid); }); }} /> : null}
        </>}
      </Card> : <Button title={options.data?.fee_exempt ? 'Acessar telemedicina' : 'Continuar para pagamento'} disabled={!patient || options.isFetching || !!payment} loading={busy} onPress={proceed} />}
    </>}
    {error ? <Banner kind="error">{error}</Banner> : null}
    <Modal visible={html !== null} animationType="slide" onRequestClose={() => setHtml(null)}>
      <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
        <View style={{ padding: 16 }}><Title>Telemedicina</Title><Button title="Voltar ao Orem" variant="outline" onPress={() => setHtml(null)} /></View>
        {html !== null ? <WebView source={{ html }} originWhitelist={['*']} javaScriptEnabled={false} domStorageEnabled={false} allowFileAccess={false} mixedContentMode="never" onShouldStartLoadWithRequest={request => request.url === 'about:blank'} onError={() => { setHtml(null); setError('Não foi possível carregar o atendimento simulado.'); }} /> : null}
      </SafeAreaView>
    </Modal>
  </Screen>;
}
