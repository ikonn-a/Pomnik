import { transaction, utcNow, validTime } from "./history.js";

function participants(db, dialog) {
  const pair = db.get(`
    SELECT i.owner_id, d.peer_id FROM dialogs d CROSS JOIN identity i
    WHERE d.ref = ? AND i.singleton = 1`, dialog);
  if (!pair) throw new Error("scope_gone");
  return pair;
}

function hasProof(acceptance, userId, now) {
  return acceptance?.user_id === userId && validTime(acceptance.accepted_at)
    && acceptance.accepted_at <= now && typeof acceptance.proof === "string"
    && /^\S+$/u.test(acceptance.proof);
}

// Внутренняя запись уже проверенных свидетельств. Пока в Telegram нет
// проверенного канала второго участника, вызывается только в тестах.
// Наличие записи само по себе не разрешает запуск модели.
export function recordConsent(db, dialog, { owner, peer, messageIds }, now = utcNow()) {
  return transaction(db, () => {
    const pair = participants(db, dialog);
    if (!hasProof(owner, pair.owner_id, now) || !hasProof(peer, pair.peer_id, now)
      || !Array.isArray(messageIds) || !messageIds.length
      || !messageIds.every(id => Number.isSafeInteger(id) && id > 0)
      || new Set(messageIds).size !== messageIds.length) {
      throw new Error("cancelled");
    }
    const id = crypto.randomUUID();
    db.run(`
      INSERT INTO consents(id, dialog, owner_id, peer_id, policy_version, purpose,
        owner_accepted_at, owner_proof, peer_accepted_at, peer_proof)
      VALUES (?, ?, ?, ?, 'v1', 'local_search', ?, ?, ?, ?)`,
      id, dialog, pair.owner_id, pair.peer_id, owner.accepted_at, owner.proof,
      peer.accepted_at, peer.proof);
    for (const messageId of messageIds) {
      const message = db.get(`
        SELECT author_id FROM messages WHERE row_id = ? AND dialog = ?`, messageId, dialog);
      if (message?.author_id !== pair.owner_id && message?.author_id !== pair.peer_id) {
        throw new Error("cancelled");
      }
      db.run("INSERT INTO consent_scope(dialog, consent_id, message_id) VALUES (?, ?, ?)",
        dialog, id, messageId);
    }
    db.run("UPDATE consents SET sealed_at = ? WHERE id = ?", now, id);
    return id;
  });
}

export function revokeConsent(db, dialog, participantId, now = utcNow()) {
  return transaction(db, () => {
    const { owner_id, peer_id } = participants(db, dialog);
    if (participantId !== owner_id && participantId !== peer_id) throw new Error("cancelled");
    // revoke_vectors очищает векторы в этой же транзакции.
    db.run(`UPDATE consents SET revoked_at = ?, revoked_by = ?
            WHERE dialog = ? AND revoked_at IS NULL`, now, participantId, dialog);
  });
}
