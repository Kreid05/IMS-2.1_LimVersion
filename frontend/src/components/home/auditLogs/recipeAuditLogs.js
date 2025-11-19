import React, { useState, useEffect, useCallback } from "react";
import { useNavigate } from 'react-router-dom';
import "./recipeAuditLogs.css";
import './Modals/viewRecipeLogModal.js';
import Sidebar from "../../sidebar";
import { FaEye } from "react-icons/fa";
import DataTable from "react-data-table-component";
import ViewRecipeLogModal from './Modals/viewRecipeLogModal';
import Header from "../../header";
import { jwtDecode } from 'jwt-decode';
import { toast, ToastContainer } from 'react-toastify';
import 'react-toastify/dist/ReactToastify.css';
import loadingAnimation from "../../../assets/animation/loading.webm";

const getAuthToken = () => localStorage.getItem("authToken");

// Hardcoded logs data
const hardcodedLogs = [
    {
        block_id: "1",
        timestamp: "2023-10-01 10:00:00",
        action: "CREATE",
        user_id: "user1",
        RecipeID: "R001",
        RecipeName: "Classic Coffee",
        Category: "Premium Coffee",
        ProductID: "P001",
        Ingredients: "Coffee Beans, Water",
        SuppliesMaterials: "Cup, Stirrer",
        AddOns: "Milk, Sugar",
        old_values: null,
        new_values: null
    },
    {
        block_id: "2",
        timestamp: "2023-10-02 11:00:00",
        action: "UPDATE",
        user_id: "user2",
        RecipeID: "R002",
        RecipeName: "Milktea Delight",
        Category: "Milktea",
        ProductID: "P002",
        Ingredients: "Tea Leaves, Milk, Sugar",
        SuppliesMaterials: "Cup, Straw",
        AddOns: "Tapioca Pearls",
        old_values: { Ingredients: "Tea Leaves, Milk" },
        new_values: { Ingredients: "Tea Leaves, Milk, Sugar" }
    },
    {
        block_id: "3",
        timestamp: "2023-10-03 12:00:00",
        action: "DELETE",
        user_id: "user3",
        RecipeID: "R003",
        RecipeName: "Frappe Special",
        Category: "Frappe",
        ProductID: "P003",
        Ingredients: "Ice, Coffee, Cream",
        SuppliesMaterials: "Glass, Spoon",
        AddOns: "Whipped Cream",
        old_values: null,
        new_values: null
    }
];

function RecipeAuditLogs() {
    const [searchQuery, setSearchQuery] = useState('');
    const [dateFrom, setDateFrom] = useState('');
    const [dateTo, setDateTo] = useState('');
    const [logs, setLogs] = useState([]);
    const navigate = useNavigate();
    const [loggedInUserDisplay, setLoggedInUserDisplay] = useState({ role: "User", name: "Current User" });
    const [filterAction, setFilterAction] = useState("all");
    const [loading, setLoading] = useState(true);
    const [showViewLogModal, setShowViewLogModal] = useState(false);
    const [selectedLog, setSelectedLog] = useState(null);

    const handleLogout = useCallback(() => {
        localStorage.removeItem('authToken');
        localStorage.removeItem('username');
        navigate('/');
    }, [navigate]);

    // authentication and authorization
    useEffect(() => {
        const token = getAuthToken();
        const storedUsername = localStorage.getItem("username");

        if (token && storedUsername) {
            try {
                const decodedToken = jwtDecode(token);
                setLoggedInUserDisplay({
                    name: storedUsername,
                    role: decodedToken.role || "User"
                });
            } catch (error) {
                console.error("Error decoding token:", error);
                handleLogout();
            }
        } else {
            console.log("No session found. Redirecting to login.");
            navigate('/');
        }
    }, [navigate, handleLogout]);

    // Load hardcoded data
    useEffect(() => {
        setLoading(true);
        // Simulate loading delay
        setTimeout(() => {
            setLogs(hardcodedLogs);
            setLoading(false);
        }, 1000);
    }, []);

    // filtering and sorting data
const filteredSortedLogs = logs
.filter((item) => {
    const matchesSearch = item.RecipeName.toLowerCase().includes(searchQuery.toLowerCase()) ||
                        item.Category.toLowerCase().includes(searchQuery.toLowerCase()) ||
                        item.action.toLowerCase().includes(searchQuery.toLowerCase()) ||
                        (item.user_id && item.user_id.toString().includes(searchQuery));
    const matchesAction = filterAction === "all" || item.action === filterAction;

    let matchesDateRange = true;
    if (dateFrom || dateTo) {
        const logDate = new Date(item.timestamp);
        logDate.setHours(0, 0, 0, 0);

        if (dateFrom) {
            const fromDate = new Date(dateFrom);
            fromDate.setHours(0, 0, 0, 0);
            matchesDateRange = matchesDateRange && logDate >= fromDate;
        }

        if (dateTo) {
            const toDate = new Date(dateTo);
            toDate.setHours(0, 0, 0, 0);
            matchesDateRange = matchesDateRange && logDate <= toDate;
        }
    }

    return matchesSearch && matchesAction && matchesDateRange;
})
.sort((a, b) => {
    // newest first
    const dateA = new Date(a.timestamp);
    const dateB = new Date(b.timestamp);
    return dateB - dateA;
});

    const handleView = (log) => {
        setSelectedLog(log);
        setShowViewLogModal(true);
    };

    const columns = [
        { name: "TIMESTAMP", selector: (row) => row.timestamp, width: "15%", center: false },
        { name: "USER", selector: (row) => row.user_id || "N/A", width: "15%", center: true },
        { name: "ACTION", selector: (row) => row.action, width: "15%", center: true,
            cell: (row) => {
                let className = "";
                if (row.action === "CREATE") className = "action-create";
                else if (row.action === "UPDATE") className = "action-update";
                else if (row.action === "DELETE") className = "action-delete";
                else className = "";

                return <span className={className}>{row.action}</span>;
            }
        },
        { name: "RECIPE NAME", selector: (row) => row.RecipeName, width: "25%", center: true },
        { name: "CATEGORY", selector: (row) => row.Category, width: "30%", center: true },
    ];

    return (
        <div className="recipe-audit-logs">
            <Sidebar />
            <div className="roles">

                <Header pageTitle="Recipe Audit Logs" />

                <div className="recipe-audit-header">
                    <div className="recipe-audit-bottom-row">
                        <input
                            type="text"
                            className="recipe-audit-search-box"
                            placeholder="Search logs..."
                            value={searchQuery}
                            onChange={(e) => setSearchQuery(e.target.value)}
                        />
                        <div className="filter-recipe-audit-container">
                            <label htmlFor="filter-recipe-audit">Filter by Action: </label>
                            <select
                                id="filter-recipe-audit"
                                className="filter-recipe-audit-select"
                                value={filterAction}
                                onChange={(e) => setFilterAction(e.target.value)}
                                >
                                <option value="all">All</option>
                                <option value="CREATE">Create</option>
                                <option value="UPDATE">Update</option>
                                <option value="DELETE">Delete</option>
                            </select>
                        </div>

                        <div className="date-filter-container">
                            <label htmlFor="date-from">From:</label>
                            <input
                                type="date"
                                id="date-from"
                                className="date-filter-input"
                                value={dateFrom}
                                onChange={(e) => setDateFrom(e.target.value)}
                            />
                        </div>

                        <div className="date-filter-container">
                            <label htmlFor="date-to">To:</label>
                            <input
                                type="date"
                                id="date-to"
                                className="date-filter-input"
                                value={dateTo}
                                onChange={(e) => setDateTo(e.target.value)}
                            />
                        </div>
                    </div>
                </div>

                <div className="recipe-audit-content">
                    {loading ? (
                        <div className="loading-container">
                            <video
                                src={loadingAnimation}
                                autoPlay
                                loop
                                muted
                                className="loading-animation"
                            />
                        </div>
                    ) : (
                        <DataTable
                            columns={columns}
                            data={filteredSortedLogs}
                            striped
                            highlightOnHover
                            responsive
                            pagination
                            paginationPerPage={9}
                            paginationRowsPerPageOptions={[9,10,15,20]}
                            onRowClicked={handleView}
                            customStyles={{
                                headCells: {
                                    style: {
                                        backgroundColor: "#4B929D",
                                        color: "#fff",
                                        fontWeight: "600",
                                        fontSize: "14px",
                                        padding: "12px",
                                        textTransform: "uppercase",
                                        textAlign: "center",
                                        letterSpacing: "1px",
                                    },
                                },
                                rows: {
                                    style: {
                                        minHeight: "55px",
                                        cursor: "pointer",
                                    },
                                },
                            }}
                            noDataComponent={<div>No logs found.</div>}
                        />
                    )}
                </div>
            </div>

            {showViewLogModal && selectedLog && (
                <ViewRecipeLogModal
                    log={selectedLog}
                    onClose={() => setShowViewLogModal(false)}
                />
            )}

            <ToastContainer />
        </div>
    );
}

export default RecipeAuditLogs;
