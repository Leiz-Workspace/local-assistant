/** Exchange one aevra- key, typed once, for the HttpOnly UI session cookie. */
const form = document.getElementById("login");
const status = document.getElementById("status");
form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const key = document.getElementById("key").value.trim();
    if (!key.startsWith("aevra-")) {
        status.textContent = "Khóa bắt đầu bằng aevra-.";
        status.className = "err";
        return;
    }
    const button = form.querySelector("button");
    button.disabled = true;
    status.className = "";
    status.textContent = "Đang kiểm khóa…";
    try {
        const response = await fetch("/ui/session/key", {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Harness-UI": "1"},
            body: JSON.stringify({key})
        });
        if (response.status === 401) throw new Error("Khóa sai, đã thu hồi hoặc hết hạn.");
        if (response.status === 403) throw new Error("Trang này chỉ mở qua đường truy cập từ xa do chủ máy chủ cấp.");
        if (!response.ok) throw new Error("Không đăng nhập được. Thử lại sau.");
        status.textContent = "Đã vào. Đang mở Aevra…";
        window.location.replace("/aevra-app/");
    } catch (error) {
        status.textContent = error.message || "Không đăng nhập được.";
        status.className = "err";
        button.disabled = false;
    }
});
