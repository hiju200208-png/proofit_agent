import { coverageRows } from "../lib/alerts.mjs";
import styles from "./Coverage.module.css";

export function Coverage({ values }) {
  const rows = coverageRows(values);
  if (!rows.length) return null;
  return (
    <section className={styles.coverage} aria-label="요건 충족률">
      <strong>요건 충족률</strong>
      {rows.map(({ key, label, value, text }) => (
        <div key={key} className={styles.row}>
          <span>{label}</span>
          <progress max="100" value={value} aria-label={label + " 요건 충족률"} />
          <b>{text}</b>
        </div>
      ))}
      <details>
        <summary>계산 기준</summary>
        확인 1점, 부분 확인·본인 진술 0.5점, 미확인 0점을 요건 수로 나눠 계산해요.
        미확인은 자료에서 확인되지 않았다는 뜻이에요. 실제 경험이 없다는 뜻은 아니에요.
      </details>
    </section>
  );
}
