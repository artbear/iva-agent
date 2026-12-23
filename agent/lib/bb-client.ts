import { createConnection } from "node:net";
import { join } from "node:path";

export function submitBB(dir: string, body: object): Promise<string> {
  return new Promise((resolve, reject) => {
    const socket = createConnection(join(dir, "iva-bb", "bridge.sock"));
    let data = "";
    socket.setEncoding("utf8").setTimeout(4000);
    socket.once("connect", () => socket.write(JSON.stringify(body) + "\n"));
    socket.on("data", (chunk) => {
      data += chunk.toString();
      if (data.length > 512) socket.destroy(new Error("size"));
    });
    socket.on("timeout", () => socket.destroy(new Error("timeout")));
    socket.on("error", () => reject(new Error("Адаптер BB недоступен.")));
    socket.on("end", () => {
      if (!/^(?:P|W)-[0-9a-f]{12}$/.test(data))
        return reject(new Error("Действие отклонено."));
      resolve(data);
    });
  });
}
