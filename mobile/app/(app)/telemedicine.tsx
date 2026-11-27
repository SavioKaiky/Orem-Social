import { useQuery } from '@tanstack/react-query';
import { useFocusEffect, useRouter } from 'expo-router';
import React, { useCallback, useRef, useState } from 'react';
import { Modal, View } from 'react-native';
import { SafeAreaView } from 'react-native-safe-area-context';
import { WebView } from 'react-native-webview';

import { Banner, Body, Button, Card, Screen, Title } from '../../src/components/ui';
import { api, messageOf } from '../../src/lib/api';
import { useAuth } from '../../src/lib/auth';
import { BillingSummary } from '../../src/lib/types';
import { colors } from '../../src/theme';

export default function TelemedicineScreen() {
  const { user } = useAuth();
  const router = useRouter();
  const allowed = user?.role === 'beneficiary';
  const [html, setHtml] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const billing = useQuery({
    queryKey: ['telemedicine-billing', user?.id],
    queryFn: () => api<BillingSummary>('/billing/me/'),
    enabled: allowed,
  });
  const { refetch } = billing;
  useFocusEffect(useCallback(() => {
    if (allowed) void refetch();
    return () => { generation.current++; setHtml(null); setBusy(false); setError(null); };
  }, [allowed, user?.id, refetch]));

  async function open() {
    const current = ++generation.current;
    setBusy(true);
    setError(null);
    try {
      const result = await api<{ mode: 'simulated'; html: string }>('/billing/telemedicine/access/', { method: 'POST' });
      if (generation.current === current) {
        if (result.mode !== 'simulated' || typeof result.html !== 'string') throw new Error('Prestador indisponível.');
        setHtml(result.html);
      }
    } catch (e) {
      if (generation.current === current) { setError(messageOf(e)); void refetch(); }
    } finally {
      if (generation.current === current) setBusy(false);
    }
  }

  if (!allowed) return <Screen><Banner kind="error">Acesso exclusivo para beneficiários.</Banner></Screen>;
  const eligible = !billing.isFetching && !billing.isError && billing.data?.telemedicine_eligible === true;
  return (
    <Screen>
      <Title>Telemedicina</Title>
      <Body muted>Atendimento médico online, sem carência.</Body>
      {billing.isFetching ? <Body>Consultando sua elegibilidade...</Body> : billing.isError ? (
        <><Banner kind="error">{messageOf(billing.error)}</Banner><Button title="Tentar novamente" onPress={() => { void refetch(); }} /></>
      ) : (
        <Card>
          <Banner kind={eligible ? 'success' : 'info'}>{eligible ? 'Benefício disponível' : 'Benefício bloqueado'}</Banner>
          <Body>{eligible ? 'Sua contribuição permite acessar a telemedicina.' : 'Confirme ou regularize sua contribuição para liberar o atendimento.'}</Body>
          {eligible ? <Button title="Acessar telemedicina" onPress={open} loading={busy} /> : billing.data?.can_renew ? <Button title="Pagar contribuição" onPress={() => router.push('/pay')} /> : null}
        </Card>
      )}
      {error ? <Banner kind="error">{error}</Banner> : null}
      <Modal visible={html !== null} animationType="slide" onRequestClose={() => setHtml(null)}>
        <SafeAreaView style={{ flex: 1, backgroundColor: colors.background }}>
          <View style={{ padding: 16 }}><Title>Telemedicina</Title><Button title="Voltar ao Orem" variant="outline" onPress={() => setHtml(null)} /></View>
          {html !== null ? <WebView source={{ html }} originWhitelist={['*']} javaScriptEnabled={false} domStorageEnabled={false} allowFileAccess={false} mixedContentMode="never" onShouldStartLoadWithRequest={(request) => request.url === 'about:blank'} onError={() => { setHtml(null); setError('Não foi possível carregar o atendimento simulado.'); }} /> : null}
        </SafeAreaView>
      </Modal>
    </Screen>
  );
}
