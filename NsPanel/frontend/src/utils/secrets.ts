/** Password generation and the firewall-scope choices shared by the install forms. */

const UPPER = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ';
const LOWER = 'abcdefghijklmnopqrstuvwxyz';
const DIGIT = '0123456789';
const ALPHANUM = UPPER + LOWER + DIGIT;
/** The one symbol used: the backend accepts it and it is inert in the SQL
 *  strings, unit files, env files and URIs the install scripts build. */
const SYMBOL = '_';

/** Letters and digits plus one `_`, with an uppercase letter, a lowercase letter
 *  and a digit always present: some tools (OpenObserve, SQL Server) refuse a
 *  password that lacks a character class. */
export function generatePassword(length = 24): string {
  const required = [UPPER, LOWER, DIGIT, SYMBOL];
  const size = Math.max(length, required.length);
  const values = new Uint32Array(size + 2 * required.length);
  crypto.getRandomValues(values);
  const chars = Array.from({ length: size }, (_, i) => ALPHANUM[values[i] % ALPHANUM.length]);
  // One distinct random position per required class (a partial shuffle).
  const positions = chars.map((_, i) => i);
  required.forEach((pool, n) => {
    const pick = n + (values[size + n] % (size - n));
    [positions[n], positions[pick]] = [positions[pick], positions[n]];
    chars[positions[n]] = pool[values[size + required.length + n] % pool.length];
  });
  return chars.join('');
}

/** Fixed subnets an install may open a port to (mirrors core/validators.py). */
export const SUBNET_OPTIONS = [
  { cidr: '10.0.0.0/8', label: 'Class A — private' },
  { cidr: '172.16.0.0/12', label: 'Class B — private' },
  { cidr: '192.168.0.0/16', label: 'Class C — private' },
  { cidr: '127.0.0.0/8', label: 'Loopback (local)' },
  { cidr: '0.0.0.0/0', label: 'Any IP — public' },
];

export const ANY_IP = '0.0.0.0/0';

/** Toggle one subnet in a selection map: "any" clears the rest, and vice versa. */
export function toggleSubnet(selected: Record<string, boolean>, cidr: string): void {
  const next = !selected[cidr];
  if (cidr === ANY_IP && next) {
    for (const key of Object.keys(selected)) selected[key] = false;
    selected[ANY_IP] = true;
    return;
  }
  selected[cidr] = next;
  if (next) selected[ANY_IP] = false;
}
