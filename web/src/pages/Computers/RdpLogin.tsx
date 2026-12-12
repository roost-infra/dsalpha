import { useId, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';

import { secureRdpOrigin, type RdpCredentials } from './desktopApi';

export function RdpLogin({ takeover, onConnect }: { takeover: boolean; onConnect: (credentials: RdpCredentials) => void }) {
  const { t } = useTranslation();
  const id = useId();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [domain, setDomain] = useState('');
  const [fingerprint, setFingerprint] = useState('');
  const cert = fingerprint.trim().toLowerCase();
  const valid = !!username.trim() && !!password && /^(?:[a-f\d]{64}|(?:[a-f\d]{2}:){31}[a-f\d]{2})$/.test(cert);
  if (!secureRdpOrigin(window.location)) return <p role="alert">{t('computer.cloud.secureRdp')}</p>;
  function submit(event: FormEvent) {
    event.preventDefault();
    if (!valid) return;
    onConnect({ username: username.trim(), password, domain: domain.trim(), certificate_sha256: cert.replaceAll(':', '') });
    setPassword('');
  }
  return <form className="grid w-full gap-3 text-left" onSubmit={submit} autoComplete="off">
    <label htmlFor={id + '-user'}>{t('computer.cloud.rdpUser')}</label>
    <Input id={id + '-user'} value={username} onChange={e => setUsername(e.target.value)} required maxLength={256} />
    <label htmlFor={id + '-password'}>{t('computer.cloud.rdpPassword')}</label>
    <Input id={id + '-password'} type="password" value={password} onChange={e => setPassword(e.target.value)} required maxLength={1024} />
    <label htmlFor={id + '-domain'}>{t('computer.cloud.rdpDomain')}</label>
    <Input id={id + '-domain'} value={domain} onChange={e => setDomain(e.target.value)} maxLength={256} />
    <label htmlFor={id + '-fingerprint'}>{t('computer.cloud.rdpFingerprint')}</label>
    <Input id={id + '-fingerprint'} value={fingerprint} onChange={e => setFingerprint(e.target.value)} required maxLength={95}
      spellCheck={false} aria-describedby={id + '-hint'} />
    <p id={id + '-hint'} className="text-xs">{t('computer.cloud.rdpFingerprintHint')}</p>
    <Button type="submit" disabled={!valid}>{t(takeover ? 'computer.cloud.takeover' : 'computer.cloud.rdpConnect')}</Button>
  </form>;
}
