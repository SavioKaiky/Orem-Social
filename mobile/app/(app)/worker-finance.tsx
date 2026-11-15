import { useQuery } from '@tanstack/react-query';
import { Redirect } from 'expo-router';
import React from 'react';

import { Banner, Body, Card, Loading, Screen, Title } from '../../src/components/ui';
import { api, messageOf } from '../../src/lib/api';
import { useAuth } from '../../src/lib/auth';
import { formatMoney } from '../../src/lib/format';

type WorkerFinanceSummary = {
  prebenda?: {
    active_holders: number;
    active_dependents: number;
    total_reais: number;
  };
};

export default function WorkerFinanceScreen() {
  const { user, loading } = useAuth();
  const isWorker = !loading && user?.role === 'worker';

  const summary = useQuery({
    queryKey: ['worker-beneficiaries-summary', user?.id],
    queryFn: () => api<WorkerFinanceSummary>('/beneficiaries/summary/'),
    enabled: isWorker,
  });
  const revenue = useQuery({
    queryKey: ['worker-monthly-revenue', user?.id],
    enabled: isWorker,
    queryFn: () => api<{ month: string; total: string }>('/billing/payments/monthly-revenue/'),
  });

  if (loading) return <Loading />;
  if (!user) return <Redirect href="/login" />;
  if (!isWorker) return <Redirect href="/(app)/home" />;

  const prebenda = summary.data?.prebenda;

  return (
    <Screen>
      <Title>Financeiro</Title>
      <Card>
        <Body>Contribuições confirmadas no mês</Body>
        {revenue.isError ? (
          <Banner kind="error">{messageOf(revenue.error)}</Banner>
        ) : revenue.data ? (
          <>
            <Body>{formatMoney(revenue.data.total)}</Body>
            <Body muted>{revenue.data.month.split('-').reverse().join('/')}</Body>
          </>
        ) : (
          <Body muted>Carregando a receita...</Body>
        )}
      </Card>
      <Card>
        <Body>Prebenda estimada</Body>
        {summary.isError ? (
          <Banner kind="error">{messageOf(summary.error)}</Banner>
        ) : summary.isPending ? (
          <Body muted>Carregando a prebenda...</Body>
        ) : prebenda ? (
          <>
            <Body>{formatMoney(prebenda.total_reais)}</Body>
            <Body>Titulares adimplentes: {prebenda.active_holders} × R$ 2,00 = {formatMoney(prebenda.active_holders * 2)}</Body>
            <Body>Dependentes ativos desses titulares: {prebenda.active_dependents} × R$ 1,00 = {formatMoney(prebenda.active_dependents)}</Body>
          </>
        ) : (
          <Body muted>Prebenda indisponível.</Body>
        )}
      </Card>
    </Screen>
  );
}